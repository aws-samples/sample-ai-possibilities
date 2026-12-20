import json

import pytest

from lerobot_dq.manifest import ManifestError, check_sources, digest, manifest_key, parse_manifest, to_dict


def valid():
    return {
        "schema_version": 1,
        "project": "p",
        "collection": "c",
        "batch": "b",
        "episodes": [
            {
                "episode_id": "e1",
                "cameras": [
                    {"camera_id": "front", "uri": "s3://bucket/uploads/p/c/shard.mp4", "start_s": 0, "end_s": 4.5},
                    {"camera_id": "wrist", "uri": "s3://bucket/uploads/p/c/wrist.mp4"},
                ],
            }
        ],
    }


def test_valid_manifest_round_trips():
    manifest = parse_manifest(valid(), key=manifest_key("p", "c", "b"))
    assert manifest.expected_cameras == ("front", "wrist")
    assert manifest.item_count == 2
    assert manifest.episodes[0].cameras[0].end_s == 4.5
    assert parse_manifest(to_dict(manifest)) == manifest


def test_digest_ignores_formatting_but_not_content():
    data = valid()
    reordered = json.loads(json.dumps(data, indent=4, sort_keys=True))
    assert digest(data) == digest(reordered)
    data["episodes"][0]["cameras"][0]["end_s"] = 5.0
    assert digest(data) != digest(reordered)


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda m: m.update(schema_version=2), "schema_version"),
        (lambda m: m.update(project="has/slash"), "project"),
        (lambda m: m.update(batch=""), "batch"),
        (lambda m: m.update(episodes=[]), "non-empty"),
        (lambda m: m["episodes"].append(m["episodes"][0]), "duplicate episode_id"),
        (lambda m: m["episodes"][0]["cameras"].append(m["episodes"][0]["cameras"][0]), "duplicate camera_id"),
        (lambda m: m["episodes"][0]["cameras"][0].update(start_s=5, end_s=5), "start_s"),
        (lambda m: m["episodes"][0]["cameras"][0].update(end_s=-1), "start_s"),
        (lambda m: m["episodes"][0]["cameras"][0].pop("uri"), "uri"),
        (lambda m: m.update(retry_of="../x"), "retry_of"),
    ],
)
def test_invalid_manifests_are_rejected(change, problem):
    data = valid()
    change(data)
    with pytest.raises(ManifestError, match=problem):
        parse_manifest(data)


def test_all_problems_are_reported_together():
    data = valid()
    data.update(project="bad id", collection="also bad")
    with pytest.raises(ManifestError) as error:
        parse_manifest(data)
    assert len(error.value.problems) == 2


def test_key_must_match_content():
    with pytest.raises(ManifestError, match="does not match"):
        parse_manifest(valid(), key="manifests/other-project/c/b.json")


def test_sources_must_stay_inside_the_project_prefix():
    manifest = parse_manifest(valid())
    check_sources(manifest, ["s3://bucket/uploads/{project}/{collection}/"])
    with pytest.raises(ManifestError, match="outside the allowed prefixes"):
        check_sources(manifest, ["s3://bucket/uploads/{project}/another-collection/"])


def test_oversized_batch_is_rejected_with_advice():
    data = valid()
    data["episodes"] = [{"episode_id": f"e{i}", "cameras": data["episodes"][0]["cameras"]} for i in range(10_001)]
    with pytest.raises(ManifestError, match="split into several batches"):
        parse_manifest(data)
