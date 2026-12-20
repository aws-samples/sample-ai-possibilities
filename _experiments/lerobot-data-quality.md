---
title: "Robot Episode Data Quality Audit with TwelveLabs Pegasus on Amazon Bedrock"
date: 2026-12-20
description: "Collecting data for vision-language-action models, world models and other physical AI systems is slow. Every episode needs a robot reset, a recording, and then someone has to check that the recording is usable: that it is complete, that it does not start or end with idle time, and that the task visibly worked. This sample automates that check and keeps every step visible, so you can read, change or replace any part of it.

Each recording goes through two stages. Deterministic checks decode the clip and verify its timestamps, duration and camera coverage. Then [TwelveLabs Pegasus 1.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-pegasus-1-5.html) on Amazon Bedrock watches the clip and reports the visible task outcome, quality flags and the usable start and end. The model's answer is validated, and the audit abstains when the evidence is ambiguous. The result is one JSON line per episode plus a report people can read.

You can use it two ways, with the same Python code behind both:

1. **A Python package and CLI** that runs on a laptop against local files or Amazon S3. A mock mode needs no AWS account.
2. **An optional AWS CDK stack**: an S3 manifest upload starts an AWS Step Functions workflow that fans out over thousands of recordings with a Distributed Map and AWS Lambda workers.

It reads [LeRobot](https://github.com/huggingface/lerobot) datasets directly, including v3 datasets where one MP4 holds many episodes. The design follows the pattern TwelveLabs shows for physical AI (timestamped, structured output from video); it is an independent sample, not a port of their product, and makes no claim of feature parity."
layout: experiment
difficulty: medium
source_folder: "experiments/lerobot-data-quality"

tags:
  - bedrock
  - twelvelabs
  - pegasus
  - video-understanding
  - physical-ai
  - robotics
  - lerobot
  - step-functions
  - python
  - cdk
  - serverless
technologies:
  - Python 3.12+
  - Amazon Bedrock (TwelveLabs Pegasus 1.5)
  - AWS Step Functions (Distributed Map)
  - AWS Lambda
  - Amazon S3
  - Amazon EventBridge
  - AWS CDK (Python)
  - PyAV (FFmpeg)
  - AWS SDK for Python (boto3)
---

# Robot Episode Data Quality Audit with TwelveLabs Pegasus on Amazon Bedrock

Audit robot recordings before you train on them: find where usable task activity starts and ends, label the visible outcome, flag quality problems, and organise episodes through metadata, without moving or changing a single video.

![Architecture](docs/architecture.png)

## Overview

Collecting data for vision-language-action models, world models and other physical AI systems is slow. Every episode needs a robot reset, a recording, and then someone has to check that the recording is usable: that it is complete, that it does not start or end with idle time, and that the task visibly worked. This sample automates that check and keeps every step visible, so you can read, change or replace any part of it.

Each recording goes through two stages. Deterministic checks decode the clip and verify its timestamps, duration and camera coverage. Then [TwelveLabs Pegasus 1.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-pegasus-1-5.html) on Amazon Bedrock watches the clip and reports the visible task outcome, quality flags and the usable start and end. The model's answer is validated, and the audit abstains when the evidence is ambiguous. The result is one JSON line per episode plus a report people can read.

You can use it two ways, with the same Python code behind both:

1. **A Python package and CLI** that runs on a laptop against local files or Amazon S3. A mock mode needs no AWS account.
2. **An optional AWS CDK stack**: an S3 manifest upload starts an AWS Step Functions workflow that fans out over thousands of recordings with a Distributed Map and AWS Lambda workers.

It reads [LeRobot](https://github.com/huggingface/lerobot) datasets directly, including v3 datasets where one MP4 holds many episodes. The design follows the pattern TwelveLabs shows for physical AI (timestamped, structured output from video); it is an independent sample, not a port of their product, and makes no claim of feature parity.

## What you get

For every batch, under `reports/<project>/<collection>/batches/<batch>/`:

| File | Purpose |
|---|---|
| `episodes.jsonl` | One line per episode: source provenance, per-camera checks and findings, model and prompt version, outcome, flags, usable start and end relative to the clip, status and reasons |
| `report.md` | The same in a form people can read |
| `accepted-episodes.json` | Episode IDs with status `pass` and their usable windows, for a training pipeline to consume |
| `retry-manifest.json` | Only when model or service errors occurred: a ready-made manifest for just those episodes |
| `summary.json` | Counts, reasons and token usage |

And for every collection, `reports/<project>/<collection>/collection-summary.md` and `.json`, which roll up finished batches and list batches still running or failed.

From a real run on public robot episodes:

```text
| Episode                    | Status         | Outcome | Usable window (s) | Flags | Reasons                          |
| episode_000001             | pass           | success | 0.9 - 6.9         | -     | -                                |
| episode_000001-padded      | pass           | success | 4.0 - 10.0        | -     | -                                |
| episode_000006-truncated   | not_assessable | -       | -                 | -     | input:observation.images.up:truncated, ... |
```

Every episode ends in exactly one of four states, and they are kept apart on purpose:

| Status | Meaning |
|---|---|
| `pass` | Assessed. The task visibly succeeded and nothing was flagged |
| `review` | Assessed, and a person should look: failed or partial task, a quality flag, low confidence, cameras that disagree, or an abstention. A valid recording of a failed attempt lands here. It is an audit result, not an error |
| `not_assessable` | The input is the problem: missing, corrupt, undecodable, truncated, or a camera is absent |
| `processing_error` | The model or a service failed. Nothing is known about the recording yet, and it goes into the retry manifest |

## Tags

- bedrock
- twelvelabs
- pegasus
- video-understanding
- physical-ai
- robotics
- lerobot
- step-functions
- python
- cdk
- serverless

## Technologies

- Python 3.12+
- Amazon Bedrock (TwelveLabs Pegasus 1.5)
- AWS Step Functions (Distributed Map)
- AWS Lambda
- Amazon S3
- Amazon EventBridge
- AWS CDK (Python)
- PyAV (FFmpeg)
- AWS SDK for Python (boto3)

## Difficulty

Medium

## Prerequisites

For the local path:

- Python 3.12, 3.13 or 3.14. [uv](https://docs.astral.sh/uv/) is recommended and installs the right Python for you; plain `pip` works too.
- Nothing else for the mock demo. No AWS account, no FFmpeg install (PyAV ships its own).

For real audits and the deployed stack, also:

- An AWS account with [access to TwelveLabs Pegasus 1.5](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html) in Amazon Bedrock. Pegasus 1.5 is only reachable through an inference profile, for example `us.twelvelabs.pegasus-1-5-v1:0`.
- AWS credentials and a default Region configured (`AWS_REGION` or `aws configure`).
- For the stack: Node.js 20+ for the CDK CLI. Docker is not needed.

Calling Pegasus and running the stack incur charges. See [Cost and quotas](#cost-and-quotas).

## Setup

```bash
git clone https://github.com/aws-samples/sample-ai-possibilities.git
cd sample-ai-possibilities/experiments/lerobot-data-quality
```

Install the exact versions this sample was tested with:

```bash
# with uv
uv sync --frozen --all-extras
source .venv/bin/activate

# or with pip
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install --no-deps -e .
```

Check the installation (under 30 seconds, no AWS access; the stack template tests are skipped if Node.js is not installed):

```bash
pytest
```

### Path 1: Python package and CLI

**Offline demo.** Generates small synthetic clips and audits them with the mock analyzer:

```bash
lerobot-dq demo
```

```text
10 episodes: 4 pass, 2 review, 4 not_assessable, 0 processing_error
report:      .../runs/demo/store/reports/demo/pick-place/batches/batch-001/report.md
episodes:    .../runs/demo/store/reports/demo/pick-place/batches/batch-001/episodes.jsonl
collection:  .../runs/demo/store/reports/demo/pick-place/collection-summary.md
```

Open the report. It covers each case the audit separates: clean episodes inside a multi-episode file, idle padding, a failed attempt, a truncated clip, a corrupt file, a missing file and a missing camera. The mock analyzer returns scripted answers, and the report says so.

**Real audit on public robot episodes.** Downloads a few episodes of [`lerobot/svla_so101_pickplace`](https://huggingface.co/datasets/lerobot/svla_so101_pickplace) (Apache-2.0, pinned to one revision, about 90 MB) and derives test clips with known properties. The originals are not modified.

```bash
export LEROBOT_DQ_INFERENCE_PROFILE=us.twelvelabs.pegasus-1-5-v1:0

lerobot-dq samples public --out runs/public
lerobot-dq preflight
lerobot-dq audit --manifest runs/public/manifest.json --store runs/store
lerobot-dq evaluate \
  --episodes runs/store/reports/svla-so101/pickplace/batches/sample-001/episodes.jsonl \
  --reference runs/public/reference.jsonl
```

This makes about 22 model calls and takes about a minute. `preflight` prints which Regions the inference profile can route to and makes no model call. `evaluate` compares the audit with what is known about the derived clips: boundary error, missed issues and abstentions.

If a run ends with processing errors, for example a connection dropped while a clip was uploading, it prints the command that audits only those episodes again.

**Your own LeRobot dataset.** Build a manifest from the dataset metadata, then audit it. Each run is one batch of one collection; add later batches to the same collection whenever they are ready.

```bash
lerobot-dq manifest from-lerobot --root /path/to/dataset \
  --project my-robot --collection kitchen-tasks --batch 2026-03-01 \
  --episodes 0-49 -o manifest.json
lerobot-dq audit --manifest manifest.json --store runs/store
lerobot-dq collection --store runs/store --project my-robot --collection kitchen-tasks
```

Running the same manifest again does nothing. Local videos are sent to Pegasus as inline clips cut by stream copy (no re-encoding, up to 25 MB each). Videos in S3 are passed by reference with a time range.

Other commands: `lerobot-dq --help`. The manifest and output formats are in [docs/reference.md](docs/reference.md).

### Path 2: deploy the workflow

Synthesize and deploy from the same environment. The stack deploys to the account and Region of your current credentials.

```bash
cd infra
npx aws-cdk@2.1149.0 bootstrap   # once per account and Region
npx aws-cdk@2.1149.0 synth
npx aws-cdk@2.1149.0 deploy
cd ..

BUCKET=$(aws cloudformation describe-stacks --stack-name LerobotDataQuality \
  --query "Stacks[0].Outputs[?OutputKey=='DataBucket'].OutputValue" --output text)
STATE_MACHINE=$(aws cloudformation describe-stacks --stack-name LerobotDataQuality \
  --query "Stacks[0].Outputs[?OutputKey=='StateMachineArn'].OutputValue" --output text)
```

**Smoke test, with no model cost.** Deploy with the mock analyzer and send a synthetic batch of 1,000 recordings through the real workflow:

```bash
(cd infra && npx aws-cdk@2.1149.0 deploy -c analyzer=mock)

lerobot-dq manifest synthetic --items 1000 --media runs/scale -o runs/scale/local.json
lerobot-dq manifest rebase runs/scale/local.json \
  --from-prefix "$PWD/runs/scale/media" --to-prefix "s3://$BUCKET/uploads/scale/synthetic" \
  -o runs/scale/manifest.json
aws s3 sync runs/scale/media "s3://$BUCKET/uploads/scale/synthetic/"
aws s3 cp runs/scale/manifest.json "s3://$BUCKET/manifests/scale/synthetic/batch-001.json"

aws stepfunctions list-executions --state-machine-arn "$STATE_MACHINE" --max-results 3
aws s3 cp "s3://$BUCKET/reports/scale/synthetic/collection-summary.md" -
```

The execution takes about four minutes at the default concurrency. Then switch back to Pegasus: `(cd infra && npx aws-cdk@2.1149.0 deploy)`.

**A real batch.** Upload videos in any order, on any day. When a batch is ready, upload its manifest; that upload is the only thing that starts work.

```bash
aws s3 sync runs/public/media "s3://$BUCKET/uploads/svla-so101/pickplace/"
lerobot-dq manifest rebase runs/public/manifest.json \
  --from-prefix "$PWD/runs/public/media" --to-prefix "s3://$BUCKET/uploads/svla-so101/pickplace" \
  -o runs/public/manifest.s3.json
aws s3 cp runs/public/manifest.s3.json "s3://$BUCKET/manifests/svla-so101/pickplace/sample-001.json"

aws s3 cp "s3://$BUCKET/reports/svla-so101/pickplace/batches/sample-001/report.md" -
```

The manifest key must be `manifests/<project>/<collection>/<batch>.json` and match the IDs inside the file. Sources must sit under `uploads/<project>/<collection>/`.

Stack settings live in [`infra/cdk.json`](infra/cdk.json) and can be overridden with `-c name=value`:

| Setting | Default | Purpose |
|---|---|---|
| `inferenceProfile` | `us.twelvelabs.pegasus-1-5-v1:0` | Bedrock inference profile to call |
| `analyzer` | `pegasus` | `mock` runs the workflow with no model calls |
| `mediaMode` | `auto` | `s3` passes an S3 reference and time range, `inline` sends a cut clip, `auto` picks `s3` for S3 sources |
| `maxConcurrency` | `5` | Recordings audited at once, which is also concurrent model calls |
| `auditMemoryMb` | `1024` | Memory of the audit worker |
| `retainData` | `true` | Keep the bucket when the stack is deleted. Set `false` for throwaway deployments |
| `sourceBucket`, `sourceBucketSsmParameter`, `sourcePrefix` | empty | Audit videos in place in an existing bucket, read-only |

## How it works

1. **Identity comes from the manifest.** Every upload is identified by project, collection and batch. Nothing is grouped by upload date, uploader or location in S3. Several contributors can add batches to one collection over days, and unrelated work stays separate.
2. **One manifest, one workflow execution.** An EventBridge rule matches new objects under `manifests/` only. Videos and report files never start anything.
3. **RegisterBatch** validates the manifest and claims the batch ID with a conditional S3 write. The same manifest delivered twice is a no-op. Different content under an existing batch ID is rejected; use a new batch ID to reprocess on purpose.
4. **Distributed Map** reads the list of recordings from S3 and runs one **AuditItem** per recording, with a concurrency limit. Each result is stored in S3 under a key derived from its identity, so a retry reuses what is already there. Transient errors are retried with bounded, jittered backoff. One bad recording never stops the batch.
5. **FinalizeBatch** combines cameras into episode verdicts, writes the reports and the retry manifest, and updates the collection summary.
6. An **EventBridge event** (`source: lerobot-dq`, `detail-type: Batch Audit Completed`) announces the result, so other systems can react.

Model calls are not exactly-once: a retried item may call the model again. Results are idempotent because they are stored by identity and reused.

More detail: [docs/operations.md](docs/operations.md) for concurrency, retries, recovery, limits and sizing, [docs/contributor-access.md](docs/contributor-access.md) for IAM scoping, [docs/reference.md](docs/reference.md) for formats.

## Using with the Physical AI Toolchain on AWS

The [Physical AI Toolchain on AWS](https://github.com/aws-samples/sample-the-physical-ai-toolchain-on-aws) keeps LeRobot datasets in a datasets bucket and trains from there. This sample can sit between "dataset landed" and "launch training" as a quality gate. Nothing is installed into the toolchain, and this sample works the same without it.

```bash
# 1. Give the audit read-only access to the toolchain's datasets bucket (same Region)
(cd infra && npx aws-cdk@2.1149.0 deploy \
  -c sourceBucketSsmParameter=/physical-ai/datasets-bucket -c sourcePrefix=groot-data)

# 2. Point a manifest at the dataset where it already is (LeRobot v2 and v3 layouts are both read)
DATASETS=$(aws ssm get-parameter --name /physical-ai/datasets-bucket --query Parameter.Value --output text)
lerobot-dq manifest from-lerobot --root training/data/ur3_lerobot_dataset \
  --project ur3 --collection pick-place --batch 2026-03-01 \
  --uri-prefix "s3://$DATASETS/groot-data/ur3/dataset" -o manifest.json
aws s3 cp manifest.json "s3://$BUCKET/manifests/ur3/pick-place/2026-03-01.json"

# 3. Train on what passed
aws s3 cp "s3://$BUCKET/reports/ur3/pick-place/batches/2026-03-01/accepted-episodes.json" -
```

Reports stay in this sample's bucket; the datasets bucket is never written to. To automate step 3, subscribe to the `Batch Audit Completed` event.

## Validation

What was actually exercised, and how:

| Area | Mocked | Tested locally | Synthesized | Run on AWS |
|---|---|---|---|---|
| Manifest validation, duplicate delivery, conflicting manifest | | Yes (112 automated tests in total) | | Yes, through the deployed workflow |
| One collection arriving in batches on different days | | Yes | | Yes, two batches into one collection |
| Unrelated collections arriving at the same time | | Yes | | Yes, submitted together |
| Missing, corrupt and truncated input | | Yes | | Yes |
| Valid recording of an unsuccessful episode | Outcome scripted in the mock | Yes, with Pegasus from the CLI | | Yes: an unfinished attempt was reported as `failure` and sent to `review` |
| Model or service error, retry manifest | Scripted in tests | Yes, and once for real: a dropped connection during a CLI run | | Yes: a wrong inference profile gave `processing_error` for every episode; the retry manifest then passed them, counted once in the collection |
| Pegasus 1.5, inline clips | | Yes, from the CLI | | Yes, in the workflow |
| Pegasus 1.5, S3 reference with time range | | Yes, from the CLI | | Yes, in the workflow |
| 1,000-recording batch | Mock analyzer | Yes | | Yes: 1,000 of 1,000 in 4 min at concurrency 5, 2 min 47 s at concurrency 8 |
| 20,000-recording batch (the per-batch limit) | Mock analyzer | | | Yes: 20,000 of 20,000 in 52 min at concurrency 8 |
| CDK stack | | 11 template tests | Yes | Deployed, updated and destroyed |
| Contributor IAM policy | | Policy shape tested | | Yes: 12 allow and deny checks with a temporary role |
| Physical AI Toolchain hooks | | Manifest from LeRobot v2 layout tested | Read-only source bucket synthesized | No. Not run against a toolchain deployment |

Results on the public sample set (Pegasus 1.5, 12 episodes, 24 recordings, through the deployed workflow):

- The batch finished in 36 seconds at concurrency 5, with 22 model calls (123,586 input and 2,632 output tokens).
- 10 episodes passed, 1 went to review, 1 was not assessable. Nothing was missed, and there were no abstentions.
- Known idle padding was excluded from the usable window on 4 of 4 padded clips.
- Usable start and end, compared with the same episode without padding: mean absolute error 0.57 s, maximum 0.97 s. The same set audited from the CLI with inline clips gave 0.25 s and 1.0 s. Pegasus reports times to roughly half a second.
- The optional boundary cross-check (`--cross-check`) doubled the model calls and changed no result on this set, so it is off by default.
- A recording that stops before the brick reaches the box, declared as a complete file, came back as `review` with outcome `failure` from both cameras. The same file declared with its original length came back as `not_assessable` (truncated) before any model call.
- Joined clip: given two episodes back to back, Pegasus segmentation found two attempts on both cameras and placed the boundary 0.8 s and 1.3 s before the true join. The first attempt ends when the arm comes to rest, slightly before the cut.

This is a small sample of one task on one robot. Treat the numbers as a smoke test, not a benchmark, and evaluate on your own data with `lerobot-dq evaluate` before relying on the output.

## Cost and quotas

- **Model**: Pegasus is billed per input and output token. On the sample set a 9-second 640x480 clip used about 5,600 input and 120 output tokens, so about 600 input tokens per second of video. See [Amazon Bedrock pricing](https://aws.amazon.com/bedrock/pricing/).
- **Concurrency**: `maxConcurrency` is the number of model calls in flight. At about 5 seconds per recording, concurrency 5 is roughly 60 requests per minute, which was the default account quota for Pegasus 1.5 cross-Region inference when this was written. Check yours under Service Quotas before raising it. Throttled calls are retried, so too high a value costs time, not correctness.
- **Everything else** (Lambda, Step Functions, S3, EventBridge) is small by comparison: the 1,000-recording mock run used about 6 minutes of Lambda time in total.

Details and formulas: [docs/operations.md](docs/operations.md).

## Limitations

- Pegasus judges what one camera shows. It can be wrong, and it reports times to about half a second. `review` and abstentions exist so that a person looks where the model is unsure; they do not replace review of a sample of `pass` episodes.
- Only the video is assessed. Actions, joint states and other sensor streams in the dataset are not checked.
- A batch holds at most 20,000 recordings. Put larger sets into several batches of the same collection.
- A source video can be at most 2 GB and 2 hours for S3 input, or a 25 MB clip for inline input (Pegasus limits). The S3 bucket must be in the Region the request is sent to.
- Geo and global inference profiles can process a request in any Region they list. Use `lerobot-dq preflight` to see where, and choose the profile that matches your data residency needs.

## Cleanup

```bash
(cd infra && npx aws-cdk@2.1149.0 destroy)
```

With the default `retainData=true`, the data bucket and its contents are kept. Delete them when you no longer need the reports. The bucket is versioned, so every version has to go:

```bash
python3 -c "import boto3, sys; b = boto3.resource('s3').Bucket(sys.argv[1]); b.object_versions.delete(); b.delete()" "$BUCKET"
```

If you deployed with `-c retainData=false`, the bucket is emptied and deleted with the stack. Two or three CloudWatch log groups named `/aws/lambda/LerobotDataQuality-...`, created by CDK helper functions, remain and can be deleted. Local outputs are under `runs/`.

## Notes

- This project is for educational purposes and it is not designed for production use. For production use, please implement proper security, scalability, and compliance measures appropriate for your use case.
- The sample dataset `lerobot/svla_so101_pickplace` is published under Apache-2.0 by its authors and is downloaded at run time, not redistributed here.


<div class='source-links'>
  <h3>View Source</h3>
  <a href='https://github.com/aws-samples/sample-ai-possibilities/tree/main/experiments/lerobot-data-quality' class='btn btn-primary'>
    View on GitHub
  </a>
</div>
