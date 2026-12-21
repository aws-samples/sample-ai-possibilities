"""What the model is asked, and how its answer is checked before anyone relies on it.

`PegasusAnalyzer` calls TwelveLabs Pegasus through Amazon Bedrock. `MockAnalyzer`
returns deterministic answers with no network access.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
from dataclasses import asdict, dataclass, field
from typing import Protocol

from .errors import ProcessingError
from .store import Source
from .video import cut_clip

# Bump when the prompt or schema changes; it is recorded with every result.
PROMPT_VERSION = "1"

OUTCOMES = ("success", "partial", "failure", "unclear")
CONFIDENCE = ("high", "medium", "low")
FLAGS = {
    "blur": "the image is out of focus or motion-blurred",
    "poor_lighting": "too dark or overexposed to see the scene",
    "occlusion": "the gripper or the target object is hidden for part of the task",
    "robot_out_of_view": "the robot leaves the frame",
    "camera_moved": "the camera shakes or changes position",
    "frozen_video": "the image stops updating while the recording continues",
    "visual_artifacts": "corruption, glitches or heavy compression",
    "human_in_view": "a person's hand or body enters the workspace",
    "repeated_attempts": "the robot needs more than one try, such as a regrasp",
}

INLINE_LIMIT_BYTES = 25 * 1024 * 1024
BOUNDARY_TOLERANCE_S = 1.0

_PROMPT = """You are auditing one recording from a robot data collection run, seen from camera "{camera}".
{task}
The recording may include idle time before the robot starts or after it finishes. Idle means the robot and the objects are not moving.

Report:
- activity_start: the time the robot first starts moving to do the task.
- activity_end: the time the robot stops moving after finishing or giving up. If it is still moving when the recording ends, use the end of the recording.
- outcome: "success" if the task is visibly completed, "partial" if only part of it is completed, "failure" if it is visibly not completed, "unclear" if this view does not show enough to decide.
- boundary_confidence: how sure you are of the two times.
- quality_flags: only problems you can see. Use an empty list if there are none.
{flags}
- notes: one or two sentences of visible evidence for the outcome.

Judge only what is visible. Do not guess."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "activity_start": {"type": "timestamp", "format": "seconds"},
        "activity_end": {"type": "timestamp", "format": "seconds"},
        "outcome": {"type": "string", "enum": list(OUTCOMES)},
        "boundary_confidence": {"type": "string", "enum": list(CONFIDENCE)},
        "quality_flags": {"type": "array", "items": {"type": "string", "enum": list(FLAGS)}},
        "notes": {"type": "string"},
    },
    "required": [
        "activity_start",
        "activity_end",
        "outcome",
        "boundary_confidence",
        "quality_flags",
        "notes",
    ],
}

_PHASES = [
    {
        "id": "phases",
        "description": "Consecutive phases of a robot recording, split by whether the robot is moving",
        "fields": [
            {
                "name": "phase",
                "type": "string",
                "description": "idle: the robot and objects are still. activity: the robot is moving",
                "enum": ["idle", "activity"],
            }
        ],
    }
]

# us.twelvelabs.pegasus-1-5-v1:0 -> twelvelabs.pegasus-1-5-v1:0
_GEO_PREFIX = re.compile(r"^(us|eu|apac|global|jp|au|ca)\.")

_RETRYABLE = {
    "ThrottlingException",
    "ServiceUnavailableException",
    "InternalServerException",
    "ModelTimeoutException",
    "ModelNotReadyException",
    "ModelErrorException",
}


@dataclass
class ClipRequest:
    source: Source
    start_s: float | None
    end_s: float | None
    duration_s: float
    task: str | None
    episode_id: str
    camera_id: str


@dataclass
class Finding:
    outcome: str = "unclear"
    usable_start_s: float | None = None
    usable_end_s: float | None = None
    boundary_confidence: str | None = None
    flags: list[str] = field(default_factory=list)
    notes: str = ""
    # Why the analyzer declined to give part of the answer.
    abstained: list[str] = field(default_factory=list)
    model: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class Analyzer(Protocol):
    name: str

    def analyze(self, clip: ClipRequest) -> Finding: ...


class PegasusAnalyzer:
    name = "pegasus"

    def __init__(
        self,
        profile_id: str,
        *,
        media_mode: str = "auto",
        bucket_owner: str | None = None,
        cross_check: bool = False,
        client=None,
        max_attempts: int = 4,
    ):
        if media_mode not in ("auto", "s3", "inline"):
            raise ValueError("media_mode must be auto, s3 or inline")
        self.profile_id = profile_id
        self.media_mode = media_mode
        self.cross_check = cross_check
        self._bucket_owner = bucket_owner
        self._client = client or _bedrock_client(max_attempts)

    def analyze(self, clip: ClipRequest) -> Finding:
        media, window, origin, mode = self._media(clip.source, clip.start_s, clip.end_s)
        task = f'Intended task: "{clip.task}".' if clip.task else "The intended task was not provided."
        flags = "\n".join(f"  - {name}: {meaning}" for name, meaning in FLAGS.items())
        body = {
            "analysis_mode": "general",
            "inputPrompt": _PROMPT.format(camera=clip.camera_id, task=task, flags=flags),
            "mediaSource": media,
            "temperature": 0,
            "maxOutputTokens": 1024,
            "responseFormat": {"type": "json_schema", "jsonSchema": _SCHEMA},
            **window,
        }

        usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0}
        answer = self._ask(body, usage) or self._ask(body, usage)
        finding = _validate(answer, origin, clip.duration_s) if answer else Finding(abstained=["invalid_model_output"])
        if self.cross_check and finding.usable_start_s is not None:
            self._cross_check(finding, media, window, origin, usage)

        finding.model = {
            "analyzer": self.name,
            "inference_profile": self.profile_id,
            "model_id": _GEO_PREFIX.sub("", self.profile_id),
            "prompt_version": PROMPT_VERSION,
            "media_mode": mode,
            **usage,
        }
        return finding

    def segments(self, source: Source, definitions: list[dict], start_s=None, end_s=None) -> list[dict]:
        """Run Pegasus segmentation and return the raw timestamped segments."""
        media, window, origin, _ = self._media(source, start_s, end_s)
        response = self._invoke(_segment_body(media, window, definitions))
        return [
            {**s, "start_sec": s["start_sec"] - origin, "end_sec": s["end_sec"] - origin}
            for s in response.get("segments", [])
        ]

    def _media(self, source: Source, start_s: float | None, end_s: float | None) -> tuple[dict, dict, float, str]:
        """Media source, time window, and the offset to subtract from model timestamps.

        With an S3 reference Pegasus returns times on the source video's clock, so the
        offset is the clip start. An inline clip is cut at a keyframe, which can sit
        slightly before the clip start.
        """
        mode = self.media_mode
        if mode == "auto":
            mode = "s3" if source.is_s3 else "inline"
        if mode == "s3":
            if not source.is_s3:
                raise ProcessingError("media_mode", f"{source.uri} is not in S3; use inline mode")
            window = {}
            if start_s is not None:
                window["start_time"] = start_s
            if end_s is not None:
                window["end_time"] = end_s
            location = {"uri": source.uri, "bucketOwner": self._owner()}
            return {"s3Location": location}, window, start_s or 0.0, mode

        data, cut_start = cut_clip(source.location, start_s, end_s)
        if len(data) > INLINE_LIMIT_BYTES:
            raise ProcessingError(
                "clip_too_large", f"clip is {len(data)} bytes; inline input is limited to 25 MB, use S3 mode"
            )
        return {"base64String": base64.b64encode(data).decode()}, {}, (start_s or 0.0) - cut_start, mode

    def _owner(self) -> str:
        if self._bucket_owner is None:
            import boto3

            self._bucket_owner = boto3.client("sts").get_caller_identity()["Account"]
        return self._bucket_owner

    def _ask(self, body: dict, usage: dict) -> dict | None:
        """One call. Returns None when the answer is cut off or is not a JSON object."""
        response = self._invoke(body)
        usage["calls"] += 1
        usage["input_tokens"] += response.get("input_tokens", 0)
        usage["output_tokens"] += response.get("output_tokens", 0)
        if response.get("stopReason") != "stop":
            return None
        try:
            answer = json.loads(response.get("message", ""))
        except json.JSONDecodeError:
            return None
        return answer if isinstance(answer, dict) else None

    def _cross_check(self, finding: Finding, media: dict, window: dict, origin: float, usage: dict) -> None:
        """Ask for the boundaries a second way and abstain when the two answers disagree."""
        response = self._invoke(_segment_body(media, window, _PHASES))
        usage["calls"] += 1
        usage["input_tokens"] += response.get("input_tokens", 0)
        usage["output_tokens"] += response.get("output_tokens", 0)
        active = [s for s in response.get("segments", []) if s.get("phase") == "activity"]
        if not active:
            finding.abstained.append("boundary_disagreement")
            return
        start = min(s["start_sec"] for s in active) - origin
        end = max(s["end_sec"] for s in active) - origin
        if (
            abs(start - finding.usable_start_s) > BOUNDARY_TOLERANCE_S
            or abs(end - finding.usable_end_s) > BOUNDARY_TOLERANCE_S
        ):
            finding.abstained.append("boundary_disagreement")

    def _invoke(self, body: dict) -> dict:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            response = self._client.invoke_model(
                modelId=self.profile_id,
                body=json.dumps(body),
                contentType="application/json",
                accept="application/json",
            )
            return json.loads(response["body"].read())
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            raise ProcessingError(code, str(exc), retryable=code in _RETRYABLE) from exc
        except BotoCoreError as exc:
            # Timeouts and connection failures.
            raise ProcessingError(type(exc).__name__, str(exc), retryable=True) from exc


class MockAnalyzer:
    """Deterministic stand-in for the model. Needs no credentials and costs nothing.

    `answers` maps an episode id to the finding to return, or to {"error": "transient"}
    or {"error": "permanent"} to simulate a model failure. Other episodes get an answer
    derived from a hash of the episode id.
    """

    name = "mock"

    def __init__(self, answers: dict[str, dict] | None = None):
        self.answers = answers or {}
        self.calls = 0
        self._lock = threading.Lock()

    def analyze(self, clip: ClipRequest) -> Finding:
        with self._lock:
            self.calls += 1
        answer = self.answers.get(clip.episode_id) or _hashed_answer(clip.episode_id)
        if "error" in answer:
            raise ProcessingError("MockModelError", "simulated model failure", retryable=answer["error"] == "transient")
        start = answer.get("usable_start_s", 0.1 * clip.duration_s)
        end = answer.get("usable_end_s", 0.9 * clip.duration_s)
        return Finding(
            outcome=answer.get("outcome", "success"),
            usable_start_s=round(min(start, clip.duration_s), 2),
            usable_end_s=round(min(end, clip.duration_s), 2),
            boundary_confidence=answer.get("boundary_confidence", "high"),
            flags=list(answer.get("flags", [])),
            notes="mock analyzer: not a model judgement",
            model={"analyzer": self.name, "prompt_version": PROMPT_VERSION, "calls": 1},
        )


def build_analyzer(name: str, **options) -> Analyzer:
    if name == "mock":
        return MockAnalyzer(options.get("answers"))
    if name == "pegasus":
        if not options.get("profile_id"):
            raise ValueError("the pegasus analyzer needs an inference profile id")
        allowed = ("profile_id", "media_mode", "bucket_owner", "cross_check", "client", "max_attempts")
        return PegasusAnalyzer(**{k: v for k, v in options.items() if k in allowed and v is not None})
    raise ValueError(f"unknown analyzer {name!r}")


def _bedrock_client(max_attempts: int):
    import boto3
    from botocore.config import Config

    config = Config(read_timeout=600, connect_timeout=10, retries={"max_attempts": max_attempts, "mode": "standard"})
    return boto3.client("bedrock-runtime", config=config)


def _segment_body(media: dict, window: dict, definitions: list[dict]) -> dict:
    return {
        "analysis_mode": "time_based_metadata",
        "mediaSource": media,
        "temperature": 0,
        "maxOutputTokens": 2048,
        "segment_time_format": "seconds",
        "segment_definitions": definitions,
        **window,
    }


def _validate(answer: dict, origin: float, duration_s: float) -> Finding:
    """Turn a model answer into a finding, abstaining on anything out of range."""
    finding = Finding(notes=str(answer.get("notes", ""))[:1000])

    outcome = answer.get("outcome")
    if outcome in OUTCOMES:
        finding.outcome = outcome
    else:
        finding.abstained.append("invalid_outcome")

    flags = answer.get("quality_flags")
    finding.flags = sorted({f for f in flags if f in FLAGS}) if isinstance(flags, list) else []

    confidence = answer.get("boundary_confidence")
    finding.boundary_confidence = confidence if confidence in CONFIDENCE else None

    try:
        start = float(answer["activity_start"]) - origin
        end = float(answer["activity_end"]) - origin
    except (KeyError, TypeError, ValueError):
        finding.abstained.append("invalid_boundaries")
        return finding
    in_range = -BOUNDARY_TOLERANCE_S <= start < end <= duration_s + BOUNDARY_TOLERANCE_S
    if not in_range:
        finding.abstained.append("invalid_boundaries")
        return finding
    finding.usable_start_s = round(max(start, 0.0), 2)
    finding.usable_end_s = round(min(end, duration_s), 2)
    return finding


def _hashed_answer(episode_id: str) -> dict:
    bucket = hashlib.sha256(episode_id.encode()).digest()[0] / 255
    if bucket < 0.80:
        return {"outcome": "success"}
    if bucket < 0.88:
        return {"outcome": "failure"}
    if bucket < 0.94:
        return {"outcome": "partial"}
    return {"outcome": "unclear", "boundary_confidence": "low"}
