# Operations

## Region and inference profile

Pegasus 1.5 on Amazon Bedrock is reached through an inference profile, not a base model ID.

| Profile | Requests can be processed in |
|---|---|
| `us.twelvelabs.pegasus-1-5-v1:0` | us-east-1, us-east-2, us-west-2 |
| `global.twelvelabs.pegasus-1-5-v1:0` | Any commercial Region the profile routes to |

Two consequences follow, and they are separate:

- **Where the request is sent** is the Region of your credentials or stack. With S3 input, the bucket must be in that Region. A geo or global profile does not change this.
- **Where the request is processed** can be any Region the profile lists. Sending a request to a regional endpoint does not mean the video is processed in that Region. If that matters for your data, choose the profile accordingly.

`lerobot-dq preflight --bucket <bucket>` prints the request Region, the profile's routing Regions, the model status, and whether the bucket is in the request Region. It makes no model call. Nothing in this sample fixes a Region or copies videos to another one.

The audit worker's IAM policy allows `bedrock:InvokeModel` on the configured inference profile and on the underlying model only when called through that profile.

## Input limits

| Limit | Value | Where it comes from |
|---|---|---|
| S3 source video | Under 2 GB, up to 2 hours | Pegasus 1.5 on Bedrock |
| Inline clip | 25 MB | Pegasus 1.5 on Bedrock |
| Recordings per batch | 20,000 | This sample, so that finalizing stays well inside one Lambda invocation |
| Manifest size | 32 MB | This sample |

With S3 input, the worker passes the S3 URI with `start_time` and `end_time`, so an episode inside a large shard is assessed without cutting or copying the file. Pegasus returns times on the source video's clock; the worker converts them to times relative to the clip. With inline input, the worker copies the packets of the clip range into memory (no re-encoding) and sends that.

## Concurrency, quotas and cost

`maxConcurrency` (stack) or `--concurrency` (CLI) is the number of recordings audited at once. Each recording is one model call, or two with the boundary cross-check.

```
model requests per minute ≈ concurrency × calls per recording × 60 / seconds per recording
```

On the sample set a recording took about 5.4 seconds, so concurrency 5 is about 55 requests per minute. When this was written, a new account had these default quotas for Pegasus 1.5: 60 cross-Region requests per minute and 30 concurrent `InvokeModel` requests. Check yours in Service Quotas (service: Amazon Bedrock, search for "Pegasus") and request an increase before raising concurrency well past them.

Going over a quota is safe: throttled calls are retried with backoff. It only makes the batch slower.

**AWS Lambda has its own limit.** Every concurrent recording is one Lambda execution. New accounts can have an account concurrency limit as low as 10, shared by all functions in the Region. Keep `maxConcurrency` below it, or request an increase. Lambda throttling is retried by the workflow too.

**Throughput without a model.** With the mock analyzer the workflow handled about 4 recordings per second at concurrency 5 and about 6 at concurrency 8. That ceiling is Step Functions starting one child execution per recording, not the worker, which took 0.3 seconds. With Pegasus the model call dominates.

**Cost.** The model is almost all of it. Pegasus is billed per input and output token; a 9-second 640x480 clip used about 5,600 input tokens (roughly 600 per second of video) and about 120 output tokens. Multiply by the number of recordings (episodes times cameras) and the [current price](https://aws.amazon.com/bedrock/pricing/). Per recording, the workflow itself adds a few Step Functions state transitions and a few seconds of a 1 GB Lambda function.

To spend less: audit one camera per episode first (`--cameras` when building the manifest), and keep the cross-check off unless boundaries matter more than cost.

## What gets retried, and by whom

| Failure | Handling |
|---|---|
| Model throttling, timeouts, 5xx, dropped connections | The worker raises `TransientError`. Step Functions retries up to 5 times, starting at 5 s, doubling, capped at 60 s, with full jitter |
| Lambda throttling or service errors | Retried by Step Functions |
| Worker timeout | Retried once |
| Model rejects the request, access denied | Not retried. Stored as a `processing_error` result with the error code |
| Retries exhausted | The item fails in the Map Run and leaves no result. Finalizing reports it as `processing_error` (`no_result`) |
| Model answer is cut off or not valid JSON | Asked once more, then the audit abstains (`review`) |
| Input missing, corrupt, undecodable, truncated | Not retried. Stored as an `input_error` result (`not_assessable`) |

The Distributed Map tolerates any number of failed items, so a batch always reaches the finalize step.

**A network problem is never reported as a bad video.** When a video read from S3 fails to decode or looks truncated, the worker downloads a complete copy and checks again before calling it an input error. A dropped connection and a corrupt file produce the same decoder error, and only the second one is the contributor's problem.

**Results are reused, model calls are not exactly-once.** A result is stored under `results/<project>/<collection>/<batch>/<episode>/<camera>.json` before the worker returns. Any retry, redrive or resumed batch finds it and skips the work. If a worker dies after the model answered but before the result was stored, the model is called again.

## Recovering

| Situation | What to do |
|---|---|
| Some episodes are `processing_error` | Upload `retry-manifest.json` from the batch report as a new manifest. It has a new batch ID, lists only those episodes, and reuses the camera results that did succeed. The collection summary counts each episode once |
| The batch failed (state `failed`) | Upload the same manifest again. It resumes, reusing stored results |
| The execution was stopped by hand | Redrive it in the Step Functions console. It continues from where it stopped and reuses stored results |
| A manifest was rejected | Read the cause on the failed execution or under `rejections/`. Fix the manifest and upload it under a new batch ID if the old one is taken |
| You want to re-audit on purpose (new prompt, new model) | Use a new batch ID. A batch ID is never overwritten |
| A manifest event never arrived | Check the dead-letter queue and the `ManifestNotDelivered` alarm, then upload the manifest again |

Subscribe an email address or chat channel to the SNS topic in the stack outputs to hear about failed or rejected batches.

## Lambda sizing

Measured in us-east-1 on arm64. "Peak memory" is the highest value reported by Lambda across all invocations.

| Function | Configured | Measured | Notes |
|---|---|---|---|
| RegisterBatch | 512 MB, 2 min | 2.8 s and 185 MB peak for a 20,000-recording manifest (5 MB) | Parses the manifest and writes the item list |
| AuditItem | 1024 MB, 15 min, 3 GB scratch | 5.4 s average, 7.4 s maximum, 180 MB peak on 9-second 640x480 AV1 clips with Pegasus through S3 input. With inline input: 4.9 s, 173 MB peak | Decode time scales with clip length and resolution; memory does not, because frames are decoded one at a time |
| FinalizeBatch | 2048 MB, 15 min | 58 s and 268 MB peak for 20,000 recordings; 7 s for 1,000 | Reads one result per recording with 32 threads and aggregates as a stream |
| MarkBatchFailed | 256 MB, 2 min | Not exercised | Runs only when the workflow fails |

Things that keep the audit worker inside its time limit:

- Clips up to 5 minutes are fully decoded. Longer clips are checked on packet timestamps and keyframes only, so decode time stays bounded for long recordings.
- The model client's read timeout (780 s) is below the function timeout (900 s). A slow model call fails as a retryable error instead of killing the function.
- Reads from S3 have a 30-second inactivity timeout and reconnect on a dropped connection.

For recordings much longer than a few minutes, expect the model call itself to take longer. Measure a few before running a large batch, and raise `auditMemoryMb` if decode time matters: Lambda gives more CPU with more memory.

The worker uses the boto3 version provided by the Lambda Python 3.13 runtime. PyAV is bundled at the exact version in `pyproject.toml`.

## Changing what is checked

Each stage is one small module, and they do not know about each other:

| To change | Edit |
|---|---|
| Deterministic checks and their thresholds | `src/lerobot_dq/checks.py` |
| The prompt, the output schema, the quality flags | `src/lerobot_dq/analyzers.py` (bump `PROMPT_VERSION`) |
| A different model or your own analyzer | Implement `analyze(clip) -> Finding` and register it in `build_analyzer` |
| How cameras combine into an episode verdict, and what counts as `review` | `fuse_episode` in `src/lerobot_dq/audit.py` |
| Report layout | `src/lerobot_dq/report.py` |
| Workflow shape, retries, concurrency | `infra/stack.py` |

After a change, run `pytest`, then `lerobot-dq evaluate` on clips you have ground truth for.
