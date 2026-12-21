import base64
import io
import json

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from lerobot_dq.analyzers import ClipRequest, MockAnalyzer, PegasusAnalyzer, build_analyzer
from lerobot_dq.errors import ProcessingError
from lerobot_dq.store import Source


class FakeBedrock:
    """Returns queued responses and records every request body."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def invoke_model(self, **kwargs):
        self.requests.append(json.loads(kwargs["body"]))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return {"body": io.BytesIO(json.dumps(response).encode())}


def answer(start, end, **fields):
    message = {
        "activity_start": start,
        "activity_end": end,
        "outcome": "success",
        "boundary_confidence": "high",
        "quality_flags": [],
        "notes": "brick is in the box",
        **fields,
    }
    return {"message": json.dumps(message), "stopReason": "stop", "input_tokens": 5000, "output_tokens": 100}


def s3_clip(start=10.0, end=18.0):
    source = Source(uri="s3://bucket/uploads/p/c/shard.mp4", location="unused", size_bytes=1)
    return ClipRequest(source, start, end, end - start, "pick the brick", "e1", "front")


def local_clip(samples, episode_id="shard-001"):
    episode = next(e for e in samples["manifest"]["episodes"] if e["episode_id"] == episode_id)
    camera = episode["cameras"][0]
    source = Source(uri=camera["uri"], location=camera["uri"], size_bytes=1)
    return ClipRequest(source, camera.get("start_s"), camera.get("end_s"), 4.0, "move the block", episode_id, "front")


def pegasus(client, **options):
    return PegasusAnalyzer("us.twelvelabs.pegasus-1-5-v1:0", client=client, bucket_owner="111122223333", **options)


def test_s3_mode_sends_a_reference_with_the_time_window():
    client = FakeBedrock(answer(11.0, 17.5))
    finding = pegasus(client).analyze(s3_clip())

    body = client.requests[0]
    assert body["mediaSource"] == {
        "s3Location": {"uri": "s3://bucket/uploads/p/c/shard.mp4", "bucketOwner": "111122223333"}
    }
    assert (body["start_time"], body["end_time"]) == (10.0, 18.0)
    assert body["responseFormat"]["type"] == "json_schema"
    assert "pick the brick" in body["inputPrompt"]
    assert finding.model["media_mode"] == "s3"
    assert finding.model["model_id"] == "twelvelabs.pegasus-1-5-v1:0"


def test_model_timestamps_are_made_relative_to_the_clip():
    # Pegasus answers on the source video's clock: 11.0 s in the shard is 1.0 s into this clip.
    finding = pegasus(FakeBedrock(answer(11.0, 17.5))).analyze(s3_clip(10.0, 18.0))
    assert (finding.usable_start_s, finding.usable_end_s) == (1.0, 7.5)
    assert finding.abstained == []


def test_inline_mode_sends_the_cut_clip_and_no_window(samples):
    client = FakeBedrock(answer(0.5, 3.5))
    finding = pegasus(client).analyze(local_clip(samples))

    body = client.requests[0]
    assert "start_time" not in body and "s3Location" not in body["mediaSource"]
    assert base64.b64decode(body["mediaSource"]["base64String"])[4:8] == b"ftyp"
    assert (finding.usable_start_s, finding.usable_end_s) == (0.5, 3.5)
    assert finding.model["media_mode"] == "inline"


def test_s3_mode_refuses_a_local_file(samples):
    with pytest.raises(ProcessingError, match="not in S3"):
        pegasus(FakeBedrock(), media_mode="s3").analyze(local_clip(samples))


@pytest.mark.parametrize(
    ("start", "end"),
    [(2.0, 30.0), (17.0, 12.0), (0.0, 5.0), ("soon", "later")],
    ids=["past the end", "end before start", "before the clip", "not numbers"],
)
def test_out_of_range_boundaries_are_dropped(start, end):
    finding = pegasus(FakeBedrock(answer(start, end))).analyze(s3_clip(10.0, 18.0))
    assert finding.usable_start_s is None and finding.usable_end_s is None
    assert finding.abstained == ["invalid_boundaries"]
    assert finding.outcome == "success"


def test_small_overshoot_is_clamped_to_the_clip():
    finding = pegasus(FakeBedrock(answer(9.6, 18.4))).analyze(s3_clip(10.0, 18.0))
    assert (finding.usable_start_s, finding.usable_end_s) == (0.0, 8.0)


def test_unusable_answer_is_asked_once_more_then_abstains():
    cut_off = {"message": '{"activity_start": 1', "stopReason": "length"}
    client = FakeBedrock(cut_off, {"message": "not json", "stopReason": "stop"})
    finding = pegasus(client).analyze(s3_clip())
    assert len(client.requests) == 2
    assert finding.outcome == "unclear" and finding.abstained == ["invalid_model_output"]
    assert finding.model["calls"] == 2


def test_second_ask_can_recover():
    client = FakeBedrock({"message": "not json", "stopReason": "stop"}, answer(11.0, 17.0))
    finding = pegasus(client).analyze(s3_clip())
    assert finding.usable_start_s == 1.0 and finding.abstained == []


def test_unknown_outcome_and_flags_are_not_trusted():
    response = answer(11.0, 17.0, outcome="probably fine", quality_flags=["blur", "made_up_flag"])
    finding = pegasus(FakeBedrock(response)).analyze(s3_clip())
    assert finding.outcome == "unclear" and "invalid_outcome" in finding.abstained
    assert finding.flags == ["blur"]


def segments(*spans):
    return {
        "segments": [{"start_sec": a, "end_sec": b, "phase": phase} for a, b, phase in spans],
        "stopReason": "stop",
        "input_tokens": 5000,
        "output_tokens": 50,
    }


def test_cross_check_agrees():
    phases = segments((10.0, 11.2, "idle"), (11.2, 17.4, "activity"), (17.4, 18.0, "idle"))
    client = FakeBedrock(answer(11.0, 17.5), phases)
    finding = pegasus(client, cross_check=True).analyze(s3_clip())
    assert client.requests[1]["analysis_mode"] == "time_based_metadata"
    assert "inputPrompt" not in client.requests[1]
    assert finding.abstained == [] and finding.model["calls"] == 2


def test_cross_check_disagreement_is_an_abstention():
    phases = segments((10.0, 14.0, "idle"), (14.0, 17.4, "activity"))
    finding = pegasus(FakeBedrock(answer(11.0, 17.5), phases), cross_check=True).analyze(s3_clip())
    assert finding.abstained == ["boundary_disagreement"]


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": "boom"}}, "InvokeModel")


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (client_error("ThrottlingException"), True),
        (client_error("ModelTimeoutException"), True),
        (client_error("ServiceUnavailableException"), True),
        (ReadTimeoutError(endpoint_url="https://bedrock"), True),
        (client_error("ValidationException"), False),
        (client_error("AccessDeniedException"), False),
    ],
)
def test_service_errors_are_classified(error, retryable):
    with pytest.raises(ProcessingError) as raised:
        pegasus(FakeBedrock(error)).analyze(s3_clip())
    assert raised.value.retryable is retryable


def test_mock_is_deterministic_and_scriptable(samples):
    clip = local_clip(samples)
    assert MockAnalyzer().analyze(clip).to_dict() == MockAnalyzer().analyze(clip).to_dict()

    scripted = MockAnalyzer({"shard-001": {"outcome": "failure", "usable_start_s": 1.0, "usable_end_s": 2.0}})
    finding = scripted.analyze(clip)
    assert (finding.outcome, finding.usable_start_s, finding.usable_end_s) == ("failure", 1.0, 2.0)

    with pytest.raises(ProcessingError) as raised:
        MockAnalyzer({"shard-001": {"error": "transient"}}).analyze(clip)
    assert raised.value.retryable


def test_pegasus_needs_an_inference_profile():
    with pytest.raises(ValueError, match="inference profile"):
        build_analyzer("pegasus")
