# Contributor access

Several people can add to the same collection, and unrelated projects can share the bucket. What keeps them apart is IAM, not the folder names. A prefix such as `uploads/alpha/kitchen/` only organises objects; anyone with `s3:PutObject` on the bucket can write anywhere in it.

## A policy per collection

Give each contributor a role or user whose policy is limited to the collections they work on:

```bash
lerobot-dq contributor-policy --bucket "$BUCKET" --project alpha --collection kitchen
```

The policy this prints allows exactly three things:

| Statement | Allows |
|---|---|
| `UploadVideosAndManifests` | `s3:PutObject` under `uploads/alpha/kitchen/` and `manifests/alpha/kitchen/` |
| `ReadOwnCollection` | `s3:GetObject` under those two prefixes and `reports/alpha/kitchen/` |
| `ListOwnCollection` | `s3:ListBucket`, restricted by an `s3:prefix` condition to the same three prefixes |

It grants no access to `results/`, `state/`, `work/`, or to any other project or collection. Attach one policy per collection for people who contribute to several.

## What the workflow enforces

IAM stops a contributor from writing outside their prefixes. The workflow closes the remaining gaps, because it runs with its own, broader role:

- **The manifest key must match its content.** `manifests/alpha/kitchen/b1.json` must declare project `alpha`, collection `kitchen`, batch `b1`. A contributor cannot submit a batch into a collection they have no write access to.
- **Sources must sit under the collection's own upload prefix.** A manifest in `alpha/kitchen` can only reference videos under `uploads/alpha/kitchen/`. Without this, a contributor could list another project's videos in their own manifest and read about them in their own report.
- **A batch ID cannot be reused with different content.** Nobody can silently replace an audited batch.

If you audit an existing dataset bucket in place (`sourceBucket` or `sourceBucketSsmParameter`), every manifest may reference that bucket and prefix. Give manifest write access only to people who are allowed to see reports about that data, or deploy one stack per group.

## Beyond this sample

For production, also consider: S3 server access logs or AWS CloudTrail data events on the bucket, a customer managed AWS KMS key, S3 Object Lock on `manifests/` if manifests must be tamper-evident, and a separate AWS account per data owner when the separation is contractual.
