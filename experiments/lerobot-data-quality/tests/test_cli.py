import json

from lerobot_dq.access import contributor_policy
from lerobot_dq.cli import _parse_ranges, main


def test_demo_runs_offline_and_writes_a_readable_report(tmp_path, capsys, monkeypatch):
    for name in ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))

    assert main(["demo", "--out", str(tmp_path)]) == 0
    assert "10 episodes: 4 pass, 2 review, 4 not_assessable, 0 processing_error" in capsys.readouterr().out

    reports = tmp_path / "store" / "reports" / "demo" / "pick-place"
    report = (reports / "batches" / "batch-001" / "report.md").read_text()
    assert "| `failed-000` | review | failure | 0.5 - 3.5 | - | outcome:failure |" in report
    assert "Mock analyzer" in report
    assert "**10 episodes audited**" in (reports / "collection-summary.md").read_text()

    episodes = reports / "batches" / "batch-001" / "episodes.jsonl"
    reference = tmp_path / "samples" / "reference.jsonl"
    assert main(["evaluate", "--episodes", str(episodes), "--reference", str(reference)]) == 0
    assert "Missed issues: 0" in capsys.readouterr().out

    # Running the same manifest again is a duplicate, not a second audit.
    manifest = str(tmp_path / "samples" / "manifest.json")
    store = str(tmp_path / "store")
    assert main(["audit", "--manifest", manifest, "--store", store, "--analyzer", "mock"]) == 0
    assert "nothing to do" in capsys.readouterr().out


def test_manifest_commands(tmp_path, capsys):
    out = tmp_path / "big.json"
    assert main(["manifest", "synthetic", "--items", "1000", "--media", str(tmp_path / "m"), "-o", str(out)]) == 0
    assert main(["manifest", "validate", str(out)]) == 0
    assert "500 episodes, 1000 recordings" in capsys.readouterr().out

    moved = tmp_path / "moved.json"
    media = str((tmp_path / "m" / "media").resolve())
    args = ["manifest", "rebase", str(out), "--from-prefix", media, "--to-prefix", "s3://bucket/uploads/scale/s1/"]
    assert main([*args, "--collection", "s1", "-o", str(moved)]) == 0
    rebased = json.loads(moved.read_text())
    assert rebased["collection"] == "s1"
    assert rebased["episodes"][0]["cameras"][0]["uri"] == "s3://bucket/uploads/scale/s1/shard_front.mp4"

    assert (
        main(["manifest", "rebase", str(out), "--from-prefix", "/elsewhere", "--to-prefix", "s3://b", "-o", "x"]) == 1
    )
    (tmp_path / "bad.json").write_text(json.dumps({"schema_version": 1}))
    assert main(["manifest", "validate", str(tmp_path / "bad.json")]) == 1
    assert "error:" in capsys.readouterr().err


def test_pegasus_without_an_inference_profile_is_an_error(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("LEROBOT_DQ_INFERENCE_PROFILE", raising=False)
    (tmp_path / "m.json").write_text("{}")
    assert main(["audit", "--manifest", str(tmp_path / "m.json"), "--store", str(tmp_path)]) == 1
    assert "inference profile" in capsys.readouterr().err


def test_contributor_policy_is_scoped_to_one_collection(capsys):
    assert main(["contributor-policy", "--bucket", "data", "--project", "alpha", "--collection", "kitchen"]) == 0
    policy = json.loads(capsys.readouterr().out)
    assert policy == contributor_policy("data", "alpha", "kitchen")

    resources = [
        r for s in policy["Statement"] for r in ([s["Resource"]] if isinstance(s["Resource"], str) else s["Resource"])
    ]
    assert all(r == "arn:aws:s3:::data" or "/alpha/kitchen/" in r for r in resources)
    writable = next(s for s in policy["Statement"] if "s3:PutObject" in s["Action"])["Resource"]
    assert not any("/reports/" in r or "/results/" in r or "/state/" in r for r in writable)
    listing = next(s for s in policy["Statement"] if s["Action"] == "s3:ListBucket")
    assert all("alpha/kitchen/" in p for p in listing["Condition"]["StringLike"]["s3:prefix"])


def test_episode_ranges():
    assert _parse_ranges("0-3,7") == [0, 1, 2, 3, 7]
