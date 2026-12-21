"""Workflow behaviour, run in-process against a local store with the mock analyzer."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import episodes, mock, raw

from lerobot_dq import batch as batches
from lerobot_dq.audit import result_key, run_item
from lerobot_dq.errors import ProcessingError
from lerobot_dq.manifest import parse_manifest
from lerobot_dq.samples import synthetic_manifest
from lerobot_dq.store import PreconditionFailed


def run(store, manifest, analyzer, resolver, owner="run-1", **options):
    options.setdefault("backoff_s", 0)
    return batches.run_local(store, raw(manifest), analyzer, resolver, owner=owner, **options)


def collection(store, project="proj", name="coll"):
    return json.loads(store.get(f"reports/{project}/{name}/collection-summary.json"))


def at(day):
    return lambda: f"2026-03-{day:02d}T09:00:00+00:00"


def test_batch_produces_reports(store, resolver, make_manifest):
    result = run(store, make_manifest(), mock(), resolver)
    summary = result["summary"]
    assert summary["counts"] == {"pass": 2, "review": 0, "not_assessable": 0, "processing_error": 0}
    for name in ("episodes.jsonl", "summary.json", "report.md", "accepted-episodes.json"):
        assert store.get(f"reports/proj/coll/batches/b1/{name}")
    accepted = json.loads(store.get("reports/proj/coll/batches/b1/accepted-episodes.json"))
    assert [e["episode_id"] for e in accepted["episodes"]] == ["shard-000", "shard-001"]
    assert store.get("reports/proj/coll/batches/b1/retry-manifest.json") is None


def test_duplicate_delivery_is_a_no_op(store, resolver, make_manifest):
    analyzer = mock()
    run(store, make_manifest(), analyzer, resolver, owner="execution-1")
    calls, report = analyzer.calls, store.get("reports/proj/coll/batches/b1/episodes.jsonl")

    # Same manifest delivered again, formatted differently, by another execution.
    again = json.dumps(make_manifest(), indent=4, sort_keys=True).encode()
    second = batches.run_local(store, again, analyzer, resolver, owner="execution-2")

    assert second["registered"]["action"] == "duplicate"
    assert analyzer.calls == calls
    assert store.get("reports/proj/coll/batches/b1/episodes.jsonl") == report


def test_duplicate_delivery_while_the_first_is_still_running(store, make_manifest):
    first = batches.register_batch(store, raw(make_manifest()), owner="execution-1")
    second = batches.register_batch(store, raw(make_manifest()), owner="execution-2")
    assert (first["action"], second["action"]) == ("process", "duplicate")


def test_retry_by_the_same_execution_is_not_a_duplicate(store, make_manifest):
    first = batches.register_batch(store, raw(make_manifest()), owner="execution-1")
    again = batches.register_batch(store, raw(make_manifest()), owner="execution-1")
    assert first == again and again["action"] == "process"


def test_conflicting_manifest_under_an_existing_batch_is_rejected(store, resolver, make_manifest):
    run(store, make_manifest(), mock(), resolver)
    before = store.get("reports/proj/coll/batches/b1/episodes.jsonl")

    changed = make_manifest(episodes=("shard-000", "shard-001", "shard-002"))
    result = run(store, changed, mock(), resolver, owner="run-2")

    assert result["registered"]["action"] == "rejected"
    assert "use a new batch id" in result["registered"]["reason"]
    assert store.get(result["registered"]["rejection_key"])
    assert store.get("reports/proj/coll/batches/b1/episodes.jsonl") == before
    assert json.loads(store.get("state/proj/coll/b1.json"))["status"] == "complete"


def test_invalid_manifest_is_rejected_with_reasons(store, resolver, make_manifest):
    result = run(store, make_manifest(project="not valid!"), mock(), resolver)
    assert result["registered"]["action"] == "rejected"
    assert "project" in json.loads(store.get(result["registered"]["rejection_key"]))["problems"][0]
    assert batches.register_batch(store, b"{not json", owner="x")["action"] == "rejected"


def test_sources_outside_the_allowed_prefix_are_rejected(store, resolver, make_manifest):
    result = run(store, make_manifest(), mock(), resolver, allowed_prefixes=["s3://bucket/uploads/{project}/"])
    assert result["registered"]["action"] == "rejected"
    assert "outside the allowed prefixes" in result["registered"]["reason"]


def test_collection_arrives_in_batches_on_different_days(store, resolver, make_manifest):
    analyzer = mock()
    run(store, make_manifest(batch="day1", episodes=("shard-000",)), analyzer, resolver, clock=at(1))
    rollup = collection(store)
    assert rollup["totals"]["episodes"] == 1 and [b["batch"] for b in rollup["batches"]] == ["day1"]
    calls = analyzer.calls

    run(store, make_manifest(batch="day3", episodes=("shard-001", "shard-002")), analyzer, resolver, clock=at(3))
    rollup = collection(store)

    assert [(b["batch"], b["status"], b["registered_at"][:10]) for b in rollup["batches"]] == [
        ("day1", "complete", "2026-03-01"),
        ("day3", "complete", "2026-03-03"),
    ]
    assert rollup["totals"]["episodes"] == 3 and rollup["totals"]["pass"] == 3
    # Only the new batch's recordings were audited.
    assert analyzer.calls - calls == 4
    assert set(episodes(store, "proj", "coll", "day1")) == {"shard-000"}


def test_collection_summary_shows_pending_and_failed_batches(store, resolver, make_manifest):
    run(store, make_manifest(batch="done"), mock(), resolver)
    batches.register_batch(store, raw(make_manifest(batch="in-flight")), owner="execution-9")
    batches.register_batch(store, raw(make_manifest(batch="broken")), owner="execution-10")
    batches.mark_batch_failed(store, "proj", "coll", "broken", "States.Timeout")

    rollup = collection(store)
    assert rollup["pending_batches"] == ["in-flight"]
    assert rollup["failed_batches"] == ["broken"]
    assert rollup["totals"]["episodes"] == 2
    report = store.get("reports/proj/coll/collection-summary.md").decode()
    assert "Still running: `in-flight`" in report and "Failed: `broken`" in report


def test_unrelated_collections_arriving_at_once_stay_separate(store, resolver, make_manifest):
    manifests = [
        make_manifest(project="alpha", collection="kitchen", batch="b1", episodes=("shard-000",)),
        make_manifest(project="alpha", collection="warehouse", batch="b1", episodes=("shard-001", "shard-002")),
        make_manifest(project="beta", collection="kitchen", batch="b1", episodes=("shard-002",)),
    ]
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda m: run(store, m, mock(), resolver, owner=m["project"] + m["collection"]), manifests))

    assert set(episodes(store, "alpha", "kitchen", "b1")) == {"shard-000"}
    assert set(episodes(store, "alpha", "warehouse", "b1")) == {"shard-001", "shard-002"}
    assert set(episodes(store, "beta", "kitchen", "b1")) == {"shard-002"}
    assert collection(store, "alpha", "kitchen")["totals"]["episodes"] == 1
    assert collection(store, "alpha", "warehouse")["totals"]["episodes"] == 2
    assert not store.list("reports/beta/warehouse/")


def test_batches_of_one_collection_finishing_together_are_all_counted(store, resolver, make_manifest):
    names = [f"b{i}" for i in range(6)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda b: run(store, make_manifest(batch=b), mock(), resolver, owner=b), names))
    rollup = collection(store)
    assert sorted(b["batch"] for b in rollup["batches"]) == names
    assert rollup["totals"]["episodes"] == 12 and not rollup["pending_batches"]


def test_collection_summary_is_recomputed_when_it_changes_underneath(store, resolver, make_manifest, monkeypatch):
    run(store, make_manifest(), mock(), resolver)
    real_put, raced = store.put, []

    def put(key, data, **conditions):
        if key.endswith("collection-summary.json") and not raced:
            raced.append(True)
            raise PreconditionFailed(key)
        return real_put(key, data, **conditions)

    monkeypatch.setattr(store, "put", put)
    assert batches.update_collection_summary(store, "proj", "coll")["totals"]["episodes"] == 2
    assert raced


def test_missing_and_corrupt_inputs_do_not_stop_the_batch(store, resolver, samples, answers):
    result = run(store, samples["manifest"], mock(answers), resolver)
    records = episodes(store, "demo", "pick-place", "batch-001")

    assert result["summary"]["counts"] == {"pass": 4, "review": 2, "not_assessable": 4, "processing_error": 0}
    assert records["missing-000"]["status"] == "not_assessable"
    assert records["missing-000"]["reasons"] == ["input:front:missing"]
    assert records["corrupt-000"]["reasons"] == ["input:front:undecodable"]
    assert records["truncated-000"]["reasons"] == ["input:front:truncated", "input:wrist:truncated"]
    assert records["one-camera-000"]["reasons"] == ["missing_camera:wrist"]
    assert records["shard-002"]["status"] == "pass"
    # An input problem is not something a retry can fix.
    assert result["summary"]["reports"]["retry_manifest"] is None


def test_valid_recording_of_a_failed_episode_is_an_audit_result(store, resolver, samples, answers):
    run(store, samples["manifest"], mock(answers), resolver)
    record = episodes(store, "demo", "pick-place", "batch-001")["failed-000"]

    assert (record["status"], record["outcome"]) == ("review", "failure")
    assert record["reasons"] == ["outcome:failure"]
    assert (record["usable_start_s"], record["usable_end_s"]) == (0.5, 3.5)
    assert all(camera["kind"] == "audited" for camera in record["cameras"])


def test_episode_record_carries_provenance(store, resolver, make_manifest):
    run(store, make_manifest(source={"repo_id": "org/dataset", "revision": "abc123"}), mock(), resolver)
    record = episodes(store, "proj", "coll", "b1")["shard-001"]
    camera = record["cameras"][0]

    assert record["dataset"] == {"repo_id": "org/dataset", "revision": "abc123"}
    assert record["model"] == {"analyzer": "mock", "prompt_version": "1"}
    assert camera["source"]["uri"].endswith("shard_front.mp4")
    assert (camera["source"]["start_s"], camera["source"]["end_s"]) == (4.0, 8.0)
    assert camera["video"]["frames"] == 60
    assert [check["name"] for check in camera["checks"]] == ["decode", "duration", "timestamps"]


def test_cameras_that_disagree_send_the_episode_to_review(store, resolver, make_manifest):
    class SplitView:
        name = "mock"

        def analyze(self, clip):
            finding = mock().analyze(clip)
            if clip.camera_id == "wrist":
                finding.outcome, finding.usable_start_s = "failure", 2.5
            return finding

    run(store, make_manifest(episodes=("shard-000",)), SplitView(), resolver)
    record = episodes(store, "proj", "coll", "b1")["shard-000"]
    assert record["status"] == "review" and record["outcome"] == "unclear"
    assert {"camera_disagreement:outcome", "camera_disagreement:boundaries"} <= set(record["reasons"])


class FailsWrist:
    """Model error on one camera of one episode, until told otherwise."""

    name = "mock"

    def __init__(self, retryable=False):
        self.failing, self.retryable, self.calls = True, retryable, []

    def analyze(self, clip):
        self.calls.append((clip.episode_id, clip.camera_id))
        if self.failing and (clip.episode_id, clip.camera_id) == ("shard-001", "wrist"):
            raise ProcessingError("ThrottlingException", "slow down", retryable=self.retryable)
        return mock().analyze(clip)


def test_model_error_yields_a_retry_manifest_for_just_those_episodes(store, resolver, make_manifest):
    analyzer = FailsWrist()
    result = run(store, make_manifest(episodes=("shard-000", "shard-001", "shard-002")), analyzer, resolver)

    assert result["summary"]["counts"] == {"pass": 2, "review": 0, "not_assessable": 0, "processing_error": 1}
    record = episodes(store, "proj", "coll", "b1")["shard-001"]
    assert record["status"] == "processing_error" and record["outcome"] is None
    assert record["reasons"] == ["processing:wrist:ThrottlingException"]

    retry = json.loads(store.get(result["summary"]["reports"]["retry_manifest"]))
    assert (retry["batch"], retry["retry_of"]) == ("b1-retry1", "b1")
    assert [e["episode_id"] for e in retry["episodes"]] == ["shard-001"]
    parse_manifest(retry)


def test_retry_batch_reuses_finished_work_and_is_counted_once(store, resolver, make_manifest):
    analyzer = FailsWrist()
    first = run(store, make_manifest(episodes=("shard-000", "shard-001", "shard-002")), analyzer, resolver)
    retry = json.loads(store.get(first["summary"]["reports"]["retry_manifest"]))

    analyzer.failing, analyzer.calls = False, []
    second = run(store, retry, analyzer, resolver, owner="run-2")

    # The front camera of the failed episode was already done; only the wrist is audited again.
    assert analyzer.calls == [("shard-001", "wrist")]
    assert second["summary"]["counts"]["pass"] == 1
    rollup = collection(store)
    assert rollup["totals"] == {"episodes": 3, "pass": 3, "review": 0, "not_assessable": 0, "processing_error": 0}
    assert [(b["batch"], b["retry_of"]) for b in rollup["batches"]] == [("b1", None), ("b1-retry1", "b1")]


def test_transient_errors_are_retried_with_a_bound(store, resolver, make_manifest):
    analyzer = FailsWrist(retryable=True)
    result = run(store, make_manifest(episodes=("shard-001",)), analyzer, resolver, attempts=3)
    assert analyzer.calls.count(("shard-001", "wrist")) == 3
    assert result["summary"]["counts"]["processing_error"] == 1


def test_rerunning_an_item_reuses_results_but_redoes_processing_errors(store, resolver, make_manifest):
    registered = batches.register_batch(store, raw(make_manifest(episodes=("shard-001",))), owner="x")
    items = [json.loads(line) for line in store.get(registered["work_key"]).decode().splitlines()]
    analyzer = FailsWrist()

    first = [run_item(store, item, analyzer, resolver) for item in items]
    assert [(r["kind"], r["reused"]) for r in first] == [("audited", False), ("processing_error", False)]

    analyzer.failing = False
    second = [run_item(store, item, analyzer, resolver) for item in items]
    assert [(r["kind"], r["reused"]) for r in second] == [("audited", True), ("audited", False)]
    assert analyzer.calls.count(("shard-001", "front")) == 1


def test_retryable_error_can_be_left_to_the_orchestrator(store, resolver, make_manifest):
    registered = batches.register_batch(store, raw(make_manifest(episodes=("shard-001",))), owner="x")
    wrist = json.loads(store.get(registered["work_key"]).decode().splitlines()[1])
    with pytest.raises(ProcessingError):
        run_item(store, wrist, FailsWrist(retryable=True), resolver, raise_retryable=True)
    assert store.get(result_key("proj", "coll", "b1", "shard-001", "wrist")) is None


def test_failed_batch_can_be_resumed_with_the_same_manifest(store, resolver, make_manifest, monkeypatch):
    analyzer = mock()
    monkeypatch.setattr(batches, "finalize_batch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    with pytest.raises(RuntimeError):
        run(store, make_manifest(), analyzer, resolver)
    assert json.loads(store.get("state/proj/coll/b1.json"))["status"] == "failed"
    assert collection(store)["failed_batches"] == ["b1"]
    monkeypatch.undo()

    calls = analyzer.calls
    result = run(store, make_manifest(), analyzer, resolver, owner="run-2")
    assert result["summary"]["counts"]["pass"] == 2
    assert analyzer.calls == calls  # nothing was audited twice
    state = json.loads(store.get("state/proj/coll/b1.json"))
    assert (state["status"], state["attempts"]) == ("complete", 2)
    assert collection(store)["failed_batches"] == []


def test_unexpected_error_in_one_item_does_not_stop_the_batch(store, resolver, make_manifest):
    class Buggy:
        name = "mock"

        def analyze(self, clip):
            if clip.episode_id == "shard-000":
                raise KeyError("bug")
            return mock().analyze(clip)

    result = run(store, make_manifest(), Buggy(), resolver)
    assert result["summary"]["counts"] == {"pass": 1, "review": 0, "not_assessable": 0, "processing_error": 1}
    assert episodes(store, "proj", "coll", "b1")["shard-000"]["reasons"] == [
        "processing:front:internal",
        "processing:wrist:internal",
    ]


def test_item_with_no_result_is_a_processing_error(store, make_manifest):
    """In the deployed workflow an item whose retries ran out leaves no result behind."""
    batches.register_batch(store, raw(make_manifest(episodes=("shard-000",))), owner="x")
    summary = batches.finalize_batch(store, "proj", "coll", "b1")
    assert summary["counts"]["processing_error"] == 1
    assert episodes(store, "proj", "coll", "b1")["shard-000"]["reasons"] == [
        "processing:front:no_result",
        "processing:wrist:no_result",
    ]
    assert summary["reports"]["retry_manifest"]


def test_thousand_item_manifest_runs_without_a_model(store, resolver, tmp_path):
    manifest = synthetic_manifest(tmp_path / "media", 1000)
    assert sum(len(e["cameras"]) for e in manifest["episodes"]) == 1000

    analyzer = mock()
    started = time.monotonic()
    result = run(store, manifest, analyzer, resolver, concurrency=8)
    elapsed = time.monotonic() - started

    summary = result["summary"]
    assert (summary["episodes"], summary["items"], analyzer.calls) == (500, 1000, 1000)
    assert sum(summary["counts"].values()) == 500 and summary["counts"]["processing_error"] == 0
    assert summary["counts"]["review"] > 0  # the mock marks some episodes failed, partial or unclear
    assert len(store.get("reports/scale/synthetic/batches/batch-001/episodes.jsonl").splitlines()) == 500
    assert elapsed < 120


class FlakyNetwork:
    """An S3 source whose streamed read is broken, as if the connection dropped part-way."""

    def __init__(self, streamed: str, complete: str):
        self.streamed, self.complete, self.downloads = streamed, complete, 0

    def resolve(self, uri):
        from lerobot_dq.store import Source

        location = "https://bucket.s3.amazonaws.com/shard.mp4?X-Amz-Signature=0000"
        return Source(uri="s3://bucket/uploads/proj/coll/shard.mp4", location=self.streamed or location, size_bytes=1)

    def local_copy(self, source):
        from contextlib import contextmanager

        @contextmanager
        def copy():
            self.downloads += 1
            yield self.complete

        return copy()


def first_item(store, make_manifest):
    registered = batches.register_batch(store, raw(make_manifest(episodes=("shard-001",))), owner="x")
    return json.loads(store.get(registered["work_key"]).decode().splitlines()[0])


def test_dropped_connection_is_not_reported_as_a_corrupt_video(store, samples, make_manifest):
    item = first_item(store, make_manifest)
    corrupt = str(samples["root"] / "media" / "corrupt_front.mp4")
    resolver = FlakyNetwork(streamed=corrupt, complete=item["uri"])

    summary = run_item(store, item, mock(), resolver)
    assert summary["kind"] == "audited" and resolver.downloads == 1


def test_short_read_is_not_reported_as_a_truncated_video(store, samples, make_manifest):
    item = first_item(store, make_manifest) | {"start_s": 0.0, "end_s": 4.0}
    short = str(samples["root"] / "media" / "truncated_front.mp4")
    resolver = FlakyNetwork(streamed=short, complete=item["uri"])
    assert run_item(store, item, mock(), resolver)["kind"] == "audited"


def test_input_error_on_a_remote_source_is_confirmed_on_a_complete_copy(store, samples, make_manifest):
    item = first_item(store, make_manifest)
    corrupt = str(samples["root"] / "media" / "corrupt_front.mp4")
    resolver = FlakyNetwork(streamed=None, complete=corrupt)

    assert run_item(store, item, mock(), resolver)["kind"] == "input_error"
    stored = store.get(result_key("proj", "coll", "b1", "shard-001", "front")).decode()
    assert resolver.downloads == 1
    assert "X-Amz-Signature" not in stored and "https://" not in stored


def test_local_copy_is_not_needed_when_the_stream_is_fine(store, make_manifest):
    item = first_item(store, make_manifest)
    resolver = FlakyNetwork(streamed=item["uri"], complete="/nonexistent")
    assert run_item(store, item, mock(), resolver)["kind"] == "audited" and resolver.downloads == 0
