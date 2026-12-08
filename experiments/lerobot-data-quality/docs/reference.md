# Formats

## Storage layout

One bucket (or one local folder with the CLI), with a prefix per role:

```
uploads/<project>/<collection>/...                         videos; read, never changed
manifests/<project>/<collection>/<batch>.json              the only thing that starts work
work/<project>/<collection>/<batch>/manifest.json          the manifest as it was accepted
work/<project>/<collection>/<batch>/items.jsonl            one line per recording, read by the Distributed Map
work/<project>/<collection>/<batch>/map-run/               Distributed Map result files
results/<project>/<collection>/<batch>/<episode>/<camera>.json    one stored result per recording
reports/<project>/<collection>/batches/<batch>/            episodes.jsonl, report.md, summary.json,
                                                           accepted-episodes.json, retry-manifest.json
reports/<project>/<collection>/collection-summary.{json,md}
state/<project>/<collection>/<batch>.json                  batch claim and status
rejections/...                                             why a manifest was refused
```

## Manifest

```json
{
  "schema_version": 1,
  "project": "my-robot",
  "collection": "kitchen-tasks",
  "batch": "2026-03-01-alice",
  "task": "put the cup on the shelf",
  "expected_cameras": ["front", "wrist"],
  "source": {"repo_id": "org/dataset", "revision": "abc123"},
  "episodes": [
    {
      "episode_id": "episode_000012",
      "task": "put the red cup on the shelf",
      "cameras": [
        {"camera_id": "front", "uri": "s3://bucket/uploads/my-robot/kitchen-tasks/front/file-000.mp4",
         "start_s": 101.3, "end_s": 112.9},
        {"camera_id": "wrist", "uri": "s3://bucket/uploads/my-robot/kitchen-tasks/wrist/file-000.mp4",
         "start_s": 101.3, "end_s": 112.9}
      ]
    }
  ]
}
```

| Field | Required | Notes |
|---|---|---|
| `schema_version` | yes | `1` |
| `project`, `collection`, `batch` | yes | Letters, digits, `.`, `_`, `-`; up to 64 characters; must start with a letter or digit |
| `episodes[].episode_id` | yes | Unique within the manifest, same character rules |
| `episodes[].cameras[].camera_id` | yes | Unique within the episode |
| `episodes[].cameras[].uri` | yes | `s3://bucket/key`, a local path, or `file://` |
| `start_s`, `end_s` | no | The episode's range inside the file, in seconds. Omit both to use the whole file |
| `task` | no | On the manifest or per episode. Given to the model as the intended task |
| `expected_cameras` | no | Every episode must have these cameras. Defaults to all cameras seen in the manifest |
| `source` | no | Free-form provenance, copied into every episode record |
| `retry_of` | no | The batch this one retries. Set by the generated retry manifest |

A batch can hold up to 20,000 recordings (episodes times cameras). A manifest is immutable: the same content delivered again is ignored, and different content under the same batch ID is rejected.

`lerobot-dq manifest from-lerobot` writes this file from LeRobot metadata. For v3 datasets it copies each episode's `from_timestamp` and `to_timestamp` per camera, so several episodes can share one MP4.

## Episode record (`episodes.jsonl`)

One line per manifest episode.

| Field | Meaning |
|---|---|
| `project`, `collection`, `batch`, `episode_id`, `task` | Identity |
| `status` | `pass`, `review`, `not_assessable` or `processing_error` |
| `reasons` | Why the status is not `pass`. See below |
| `outcome` | `success`, `partial`, `failure`, `unclear`; `null` when not assessed |
| `flags` | Quality flags seen by any camera |
| `usable_start_s`, `usable_end_s` | Seconds from the start of the clip. The earliest start and latest end across cameras |
| `model` | Analyzer, inference profile, model ID, prompt version, media mode |
| `dataset` | The manifest's `source` |
| `cameras[]` | Per camera: `source` (URI, range, size, ETag, version), `video` (codec, size, frame counts), `checks`, `finding`, `error`, `audited_at` |

`cameras[].finding` holds what the model said for that camera: `outcome`, `usable_start_s`, `usable_end_s`, `boundary_confidence`, `flags`, `notes`, `abstained`, and `model` with token counts. Times in the free-text `notes` are on the source video's clock, not the clip's.

### Reasons

| Reason | Status it leads to |
|---|---|
| `outcome:failure`, `outcome:partial`, `outcome:unclear` | `review` |
| `flag:<name>` | `review` |
| `low_boundary_confidence`, `no_usable_window` | `review` |
| `abstained:invalid_model_output`, `abstained:invalid_boundaries`, `abstained:invalid_outcome`, `abstained:boundary_disagreement` | `review` |
| `camera_disagreement:outcome`, `camera_disagreement:boundaries` | `review` |
| `check:timestamps:<camera>` | `review` |
| `input:<camera>:missing`, `input:<camera>:undecodable`, `input:<camera>:truncated` | `not_assessable` |
| `missing_camera:<camera>` | `not_assessable` |
| `processing:<camera>:<error code>`, `processing:<camera>:no_result` | `processing_error` |

### Quality flags

`blur`, `poor_lighting`, `occlusion`, `robot_out_of_view`, `camera_moved`, `frozen_video`, `visual_artifacts`, `human_in_view`, `repeated_attempts`. The list and the wording given to the model are in [`analyzers.py`](../src/lerobot_dq/analyzers.py); change them there and bump `PROMPT_VERSION`.

### How cameras are combined

- A camera that answers `unclear` does not contradict one that can see the result. Two cameras that give different definite outcomes make the episode `unclear` with `camera_disagreement:outcome`.
- The usable window keeps everything any camera saw as activity. If cameras differ by more than one second, the episode gets `camera_disagreement:boundaries`.
- Any input problem on any expected camera makes the episode `not_assessable`.

## Completion event

Published to the default event bus when a batch finishes:

```json
{
  "source": "lerobot-dq",
  "detail-type": "Batch Audit Completed",
  "detail": {
    "bucket": "…",
    "project": "my-robot", "collection": "kitchen-tasks", "batch": "2026-03-01-alice",
    "retry_of": null,
    "completed_at": "2026-03-01T10:15:00+00:00",
    "episodes": 50, "items": 100,
    "counts": {"pass": 41, "review": 6, "not_assessable": 2, "processing_error": 1},
    "reports": {
      "episodes": "reports/…/episodes.jsonl",
      "report": "reports/…/report.md",
      "accepted": "reports/…/accepted-episodes.json",
      "retry_manifest": "reports/…/retry-manifest.json"
    }
  }
}
```

## Reference file for `lerobot-dq evaluate`

JSON lines, one per episode you have ground truth for. Use any of:

| Field | Meaning |
|---|---|
| `usable_start_s`, `usable_end_s` | Boundaries from a person, or known offsets |
| `pad_head_s`, `pad_tail_s` | Idle padding known to be in the clip. The audit should exclude it |
| `control_episode_id` | The same episode without padding, audited in the same run. Boundaries are compared after removing the padding |
| `expected_status`, `outcome`, `flags` | What the audit should report. Differences are listed as missed issues |
