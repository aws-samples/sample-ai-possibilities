import json

import pytest

from lerobot_dq.analyzers import MockAnalyzer
from lerobot_dq.samples import make_synthetic
from lerobot_dq.store import LocalStore, SourceResolver


@pytest.fixture(scope="session")
def samples(tmp_path_factory):
    """Synthetic clips, generated once per test run."""
    root = tmp_path_factory.mktemp("samples")
    manifest, reference = make_synthetic(root)
    return {"root": root, "manifest": manifest, "reference": reference}


@pytest.fixture
def store(tmp_path):
    return LocalStore(tmp_path / "store")


@pytest.fixture
def resolver():
    return SourceResolver()


@pytest.fixture
def make_manifest(samples):
    """A manifest over the clean shard episodes, with ids chosen by the test."""

    def build(project="proj", collection="coll", batch="b1", episodes=("shard-000", "shard-001"), **extra):
        base = samples["manifest"]
        chosen = [e for e in base["episodes"] if e["episode_id"] in episodes]
        return {**base, "project": project, "collection": collection, "batch": batch, "episodes": chosen, **extra}

    return build


@pytest.fixture
def answers(samples):
    return {r["episode_id"]: r for r in samples["reference"]}


def raw(manifest: dict) -> bytes:
    return json.dumps(manifest).encode()


def episodes(store, project, collection, batch) -> dict:
    data = store.get(f"reports/{project}/{collection}/batches/{batch}/episodes.jsonl").decode()
    return {r["episode_id"]: r for r in map(json.loads, data.splitlines())}


def mock(answers=None) -> MockAnalyzer:
    """Clean shard episodes succeed unless the test says otherwise; other ids get the hashed default."""
    success = {f"shard-00{i}": {"outcome": "success"} for i in range(3)}
    return MockAnalyzer({**success, **(answers or {})})
