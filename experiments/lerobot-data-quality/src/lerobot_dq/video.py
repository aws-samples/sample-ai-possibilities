"""Decode a clip range and cut it without re-encoding. Source files are only ever read."""

from __future__ import annotations

import io
from dataclasses import asdict, dataclass

import av

from .errors import InputError, ProcessingError

# Longer clips are checked on keyframes only, so decode time stays bounded.
FULL_DECODE_LIMIT_S = 300.0


@dataclass
class ClipStats:
    codec: str
    width: int
    height: int
    fps: float
    container_duration_s: float | None
    decode_mode: str
    frames: int
    decoded_frames: int
    first_frame_s: float | None
    last_frame_s: float | None
    max_gap_s: float
    duplicate_timestamps: int

    def to_dict(self) -> dict:
        return asdict(self)


def probe_clip(location: str, start_s: float | None, end_s: float | None) -> ClipStats:
    """Read every packet in [start_s, end_s) for its timestamp and decode the frames."""
    try:
        with _open(location) as container:
            stream = _video_stream(container)
            time_base = stream.time_base
            fps = float(stream.average_rate or 0)
            half_frame = 0.5 / fps if fps else 0.0
            lower = (start_s or 0.0) - half_frame
            upper = None if end_s is None else end_s - half_frame
            duration = float(stream.duration * time_base) if stream.duration else None

            span = (end_s if end_s is not None else duration or 0.0) - (start_s or 0.0)
            keyframes_only = span > FULL_DECODE_LIMIT_S
            if keyframes_only:
                stream.codec_context.skip_frame = "NONKEY"
            if start_s:
                container.seek(int(start_s / time_base), stream=stream, backward=True)

            def in_range(pts) -> bool:
                at = float(pts * time_base)
                return at >= lower and (upper is None or at < upper)

            times, decoded, flushed = [], 0, False
            for packet in container.demux(stream):
                if packet.dts is None:
                    flushed = True  # demux ends with an empty packet that drains the decoder
                elif upper is not None and float(packet.dts * time_base) >= upper:
                    break
                elif packet.pts is not None and in_range(packet.pts):
                    times.append(float(packet.pts * time_base))
                decoded += sum(f.pts is not None and in_range(f.pts) for f in packet.decode())
            if not flushed:
                decoded += sum(f.pts is not None and in_range(f.pts) for f in stream.codec_context.decode(None))

            times.sort()
            gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
            return ClipStats(
                codec=stream.codec_context.codec.name,
                width=stream.width,
                height=stream.height,
                fps=fps,
                container_duration_s=duration,
                decode_mode="keyframes" if keyframes_only else "full",
                frames=len(times),
                decoded_frames=decoded,
                first_frame_s=times[0] if times else None,
                last_frame_s=times[-1] if times else None,
                max_gap_s=max(gaps, default=0.0),
                duplicate_timestamps=sum(g <= 0 for g in gaps),
            )
    except av.error.FFmpegError as exc:
        raise InputError("undecodable", f"cannot decode video: {_reason(exc)}") from exc


def cut_clip(location: str, start_s: float | None, end_s: float | None) -> tuple[bytes, float]:
    """Copy the packets for a clip range into an in-memory MP4.

    The cut starts at the keyframe at or before start_s, so the second value returned
    is where the clip really starts in the source.
    """
    buffer = io.BytesIO()
    cut_start = 0.0
    try:
        with _open(location) as source, av.open(buffer, "w", format="mp4") as output:
            stream = _video_stream(source)
            fps = float(stream.average_rate or 0)
            upper = None if end_s is None else end_s - (0.5 / fps if fps else 0.0)
            out_stream = output.add_stream_from_template(stream, opaque=True)
            if start_s:
                source.seek(int(start_s / stream.time_base), stream=stream, backward=True)

            first_pts = None
            for packet in source.demux(stream):
                if packet.pts is None or packet.dts is None:
                    continue
                if first_pts is None:
                    if not packet.is_keyframe:
                        continue
                    first_pts = packet.pts
                    cut_start = float(first_pts * stream.time_base)
                if upper is not None and float(packet.pts * stream.time_base) >= upper:
                    break
                packet.pts -= first_pts
                packet.dts -= first_pts
                packet.stream = out_stream
                output.mux(packet)
    except av.error.FFmpegError as exc:
        # The range has already been decoded once, so this is a read problem, not a bad file.
        raise ProcessingError("source_read", f"cannot cut clip: {_reason(exc)}", retryable=True) from exc
    return buffer.getvalue(), cut_start


def _open(location: str):
    if location.startswith("http"):
        # Reconnect instead of treating a dropped connection as the end of the file, and never hang.
        options = {"reconnect": "1", "reconnect_on_network_error": "1", "reconnect_delay_max": "4"}
        return av.open(location, options={**options, "rw_timeout": "30000000"})
    return av.open(location)


def _reason(exc: av.error.FFmpegError) -> str:
    """The error without the file name: a presigned URL must never reach a result file."""
    return exc.strerror or type(exc).__name__


def _video_stream(container):
    if not container.streams.video:
        raise InputError("undecodable", "no video stream")
    return container.streams.video[0]
