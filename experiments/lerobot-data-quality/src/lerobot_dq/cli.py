"""Command line entry point: `lerobot-dq <command>`."""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

from . import batch as batches
from .access import contributor_policy
from .analyzers import build_analyzer
from .evaluate import ATTEMPTS, boundary_error, evaluate, evaluation_report
from .lerobot import manifest_from_lerobot
from .manifest import ManifestError, parse_manifest
from .store import SourceResolver, open_store

PROFILE_ENV = "LEROBOT_DQ_INFERENCE_PROFILE"


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.run(args) or 0
    except (ManifestError, ValueError, RuntimeError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_demo(args) -> int:
    """Generate synthetic clips and audit them with the mock analyzer. No AWS access."""
    from .samples import make_synthetic

    out = Path(args.out)
    manifest, reference = make_synthetic(out / "samples")
    (out / "samples" / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (out / "samples" / "reference.jsonl").write_text("".join(json.dumps(r) + "\n" for r in reference))
    store = open_store(str(out / "store"))
    analyzer = build_analyzer("mock", answers={r["episode_id"]: r for r in reference})
    result = batches.run_local(store, json.dumps(manifest).encode(), analyzer, SourceResolver(), owner=uuid.uuid4().hex)
    return _print_run(store, result)


def cmd_audit(args) -> int:
    answers = None
    if args.answers:
        answers = {r["episode_id"]: r for r in _read_jsonl(args.answers)}
    profile = args.inference_profile or os.environ.get(PROFILE_ENV)
    analyzer = build_analyzer(
        args.analyzer,
        answers=answers,
        profile_id=profile,
        media_mode=args.media_mode,
        cross_check=args.cross_check,
        bucket_owner=args.bucket_owner,
    )
    store = open_store(args.store)
    result = batches.run_local(
        store,
        Path(args.manifest).read_bytes(),
        analyzer,
        SourceResolver(),
        owner=uuid.uuid4().hex,
        concurrency=args.concurrency,
        allowed_prefixes=args.allowed_prefix,
    )
    return _print_run(store, result)


def cmd_collection(args) -> int:
    store = open_store(args.store)
    batches.update_collection_summary(store, args.project, args.collection)
    print(store.get(f"reports/{args.project}/{args.collection}/collection-summary.md").decode())
    return 0


def cmd_evaluate(args) -> int:
    result = evaluate(_read_jsonl(args.episodes), _read_jsonl(args.reference), args.tolerance)
    report = evaluation_report(result)
    if args.out:
        Path(args.out).write_text(report)
        Path(args.out).with_suffix(".json").write_text(json.dumps(result, indent=2))
    print(report)
    return 0


def cmd_boundary(args) -> int:
    """Find the join in clips made of two episodes back to back."""
    profile = args.inference_profile or os.environ.get(PROFILE_ENV)
    analyzer = build_analyzer("pegasus", profile_id=profile, media_mode=args.media_mode)
    resolver = SourceResolver()
    for test in json.loads(Path(args.tests).read_text()):
        segments = analyzer.segments(resolver.resolve(test["uri"]), ATTEMPTS)
        print(json.dumps({"uri": test["uri"], **boundary_error(segments, test["expected_boundary_s"])}))
    return 0


def cmd_manifest_from_lerobot(args) -> int:
    source = {k: v for k, v in (("repo_id", args.repo_id), ("revision", args.revision)) if v}
    manifest = manifest_from_lerobot(
        args.root,
        project=args.project,
        collection=args.collection,
        batch=args.batch,
        uri_prefix=args.uri_prefix,
        episodes=_parse_ranges(args.episodes) if args.episodes else None,
        cameras=args.cameras.split(",") if args.cameras else None,
        source=source,
    )
    parse_manifest(manifest)
    return _write_manifest(manifest, args.out)


def cmd_manifest_validate(args) -> int:
    manifest = parse_manifest(json.loads(Path(args.manifest).read_text()))
    print(
        f"valid: {manifest.project}/{manifest.collection}/{manifest.batch}, "
        f"{len(manifest.episodes)} episodes, {manifest.item_count} recordings"
    )
    return 0


def cmd_manifest_rebase(args) -> int:
    """Point a manifest at another location, for example after uploading local samples to S3."""
    manifest = json.loads(Path(args.manifest).read_text())
    old, new = args.from_prefix.rstrip("/"), args.to_prefix.rstrip("/")
    for episode in manifest["episodes"]:
        for camera in episode["cameras"]:
            if not camera["uri"].startswith(old):
                raise ValueError(f"{camera['uri']} does not start with {old}")
            camera["uri"] = new + camera["uri"][len(old) :]
    for name in ("project", "collection", "batch"):
        if getattr(args, name):
            manifest[name] = getattr(args, name)
    parse_manifest(manifest)
    return _write_manifest(manifest, args.out)


def cmd_manifest_synthetic(args) -> int:
    from .samples import synthetic_manifest

    manifest = synthetic_manifest(
        args.media, args.items, project=args.project, collection=args.collection, batch=args.batch
    )
    parse_manifest(manifest)
    return _write_manifest(manifest, args.out)


def cmd_samples_public(args) -> int:
    from .samples import PUBLIC_REPO, PUBLIC_REVISION, make_public_samples

    manifest = make_public_samples(args.out)
    print(f"{PUBLIC_REPO} @ {PUBLIC_REVISION}: {len(manifest['episodes'])} episodes")
    print(f"wrote {args.out}/manifest.json, reference.jsonl, boundary-tests.json")
    return 0


def cmd_preflight(args) -> int:
    """Show where an inference profile can run a request and what the model accepts. No inference."""
    import boto3

    profile_id = args.inference_profile or os.environ.get(PROFILE_ENV)
    if not profile_id:
        raise ValueError(f"pass --inference-profile or set {PROFILE_ENV}")
    bedrock = boto3.client("bedrock")
    region = bedrock.meta.region_name
    profile = bedrock.get_inference_profile(inferenceProfileIdentifier=profile_id)
    arns = [m["modelArn"] for m in profile["models"]]
    regions = sorted({arn.split(":")[3] for arn in arns if arn.split(":")[3]})
    print(f"request region:    {region}")
    print(f"inference profile: {profile['inferenceProfileId']} ({profile['status']}, {profile['type']})")
    print(f"can be served in:  {', '.join(regions) or 'any commercial Region (global profile)'}")
    model_id = arns[0].split("/")[-1]
    model = bedrock.get_foundation_model(modelIdentifier=model_id)["modelDetails"]
    print(f"model:             {model_id} ({model['modelLifecycle']['status']}), input {model['inputModalities']}")
    print("A geo or global profile may process the request outside the request region.")
    if args.bucket:
        location = boto3.client("s3").get_bucket_location(Bucket=args.bucket)["LocationConstraint"] or "us-east-1"
        verdict = "ok" if location == region else "MISMATCH: S3 media mode needs the bucket in the request region"
        print(f"bucket region:     {location} ({verdict})")
        return 0 if location == region else 1
    return 0


def cmd_contributor_policy(args) -> int:
    print(json.dumps(contributor_policy(args.bucket, args.project, args.collection, args.partition), indent=2))
    return 0


def _print_run(store, result: dict) -> int:
    registered, summary = result["registered"], result["summary"]
    if registered["action"] == "rejected":
        print(f"manifest rejected: {registered['reason']}", file=sys.stderr)
        return 2
    if registered["action"] == "duplicate":
        print(f"nothing to do: {registered['reason']}")
        return 0
    counts = ", ".join(f"{count} {status}" for status, count in summary["counts"].items())
    print(f"{summary['episodes']} episodes: {counts}")
    print(f"report:      {store.uri(summary['reports']['report'])}")
    print(f"episodes:    {store.uri(summary['reports']['episodes'])}")
    retry = summary["reports"]["retry_manifest"]
    if retry:
        failed = summary["counts"]["processing_error"]
        print(f"{failed} episode(s) hit a model or service error. To audit only those, run:")
        print(f"  lerobot-dq audit --manifest {store.uri(retry)} --store <same store>")
    print(f"collection:  {store.uri('reports/{project}/{collection}/collection-summary.md'.format(**summary))}")
    return 0


def _write_manifest(manifest: dict, out: str) -> int:
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(manifest, indent=2))
    items = sum(len(e["cameras"]) for e in manifest["episodes"])
    print(f"wrote {out}: {len(manifest['episodes'])} episodes, {items} recordings")
    return 0


def _read_jsonl(path: str) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def _parse_ranges(text: str) -> list[int]:
    """`0-3,7` -> [0, 1, 2, 3, 7]"""
    out: list[int] = []
    for part in text.split(","):
        first, _, last = part.partition("-")
        out += range(int(first), int(last or first) + 1)
    return out


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lerobot-dq", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(parent, name, run, help_text):
        sub = parent.add_parser(name, help=help_text, description=help_text)
        sub.set_defaults(run=run)
        return sub

    def model_options(sub):
        sub.add_argument("--inference-profile", help=f"Bedrock inference profile id (or set {PROFILE_ENV})")
        sub.add_argument("--media-mode", choices=["auto", "s3", "inline"], default="auto")

    demo = add(commands, "demo", cmd_demo, "offline demo: synthetic clips, mock analyzer, no AWS access")
    demo.add_argument("--out", default="runs/demo")

    audit = add(commands, "audit", cmd_audit, "audit one batch manifest and write its reports")
    audit.add_argument("--manifest", required=True)
    audit.add_argument("--store", default="runs/store", help="folder or s3://bucket/prefix for results and reports")
    audit.add_argument("--analyzer", choices=["pegasus", "mock"], default="pegasus")
    model_options(audit)
    audit.add_argument("--cross-check", action="store_true", help="confirm boundaries with a second, segmentation call")
    audit.add_argument("--bucket-owner", help="account id that owns the source bucket (default: the caller's)")
    audit.add_argument("--answers", help="reference.jsonl used as the mock analyzer's answer key")
    audit.add_argument("--concurrency", type=int, default=2, help="recordings audited at the same time")
    audit.add_argument("--allowed-prefix", action="append", help="only accept sources under this prefix")

    collection = add(commands, "collection", cmd_collection, "print the roll-up of a collection")
    collection.add_argument("--store", default="runs/store")
    collection.add_argument("--project", required=True)
    collection.add_argument("--collection", required=True)

    evaluation = add(commands, "evaluate", cmd_evaluate, "compare results with a reference")
    evaluation.add_argument("--episodes", required=True, help="episodes.jsonl written by an audit")
    evaluation.add_argument("--reference", required=True)
    evaluation.add_argument("--tolerance", type=float, default=1.0, help="seconds")
    evaluation.add_argument("--out", help="write the report here (.md, with .json next to it)")

    boundary = add(commands, "boundary", cmd_boundary, "detect the join in clips made of two episodes")
    boundary.add_argument("--tests", required=True, help="boundary-tests.json written by `samples public`")
    model_options(boundary)

    manifest = commands.add_parser("manifest", help="create and check manifests").add_subparsers(required=True)
    from_lerobot = add(manifest, "from-lerobot", cmd_manifest_from_lerobot, "build a manifest from a LeRobot dataset")
    from_lerobot.add_argument("--root", required=True, help="local dataset folder containing meta/info.json")
    for name in ("project", "collection", "batch"):
        from_lerobot.add_argument(f"--{name}", required=True)
    from_lerobot.add_argument("--uri-prefix", help="where the dataset lives, e.g. s3://bucket/uploads/p/c/dataset")
    from_lerobot.add_argument("--episodes", help="episode indices, e.g. 0-9,12 (default: all)")
    from_lerobot.add_argument("--cameras", help="comma-separated video keys (default: all)")
    from_lerobot.add_argument("--repo-id", help="recorded as provenance")
    from_lerobot.add_argument("--revision", help="recorded as provenance")
    from_lerobot.add_argument("--out", "-o", required=True)

    validate = add(manifest, "validate", cmd_manifest_validate, "check a manifest file")
    validate.add_argument("manifest")

    rebase = add(manifest, "rebase", cmd_manifest_rebase, "rewrite source locations and optionally ids")
    rebase.add_argument("manifest")
    rebase.add_argument("--from-prefix", required=True)
    rebase.add_argument("--to-prefix", required=True)
    for name in ("project", "collection", "batch"):
        rebase.add_argument(f"--{name}")
    rebase.add_argument("--out", "-o", required=True)

    synthetic = add(manifest, "synthetic", cmd_manifest_synthetic, "large manifest over a few generated clips")
    synthetic.add_argument("--items", type=int, default=1000, help="recordings (episode x camera)")
    synthetic.add_argument("--media", default="runs/scale", help="folder for the generated clips")
    synthetic.add_argument("--project", default="scale")
    synthetic.add_argument("--collection", default="synthetic")
    synthetic.add_argument("--batch", default="batch-001")
    synthetic.add_argument("--out", "-o", required=True)

    samples = commands.add_parser("samples", help="prepare sample inputs").add_subparsers(required=True)
    public = add(samples, "public", cmd_samples_public, "download pinned public episodes and derive test clips")
    public.add_argument("--out", default="runs/public")

    preflight = add(commands, "preflight", cmd_preflight, "show inference profile routing and model status")
    preflight.add_argument("--inference-profile")
    preflight.add_argument("--bucket", help="also check this bucket is in the request region")

    policy = add(commands, "contributor-policy", cmd_contributor_policy, "print an IAM policy for one collection")
    policy.add_argument("--bucket", required=True)
    policy.add_argument("--project", required=True)
    policy.add_argument("--collection", required=True)
    policy.add_argument("--partition", default="aws")
    return parser


if __name__ == "__main__":
    sys.exit(main())
