"""als-hub-dev against a real Tiled 0.2.21 with the hub's tag policy: publish a small bundle with a service key.

Skipped unless the environment names a running server (it never starts one and never touches an ALS host)::

    F2W_HUB_TILED_URL=http://127.0.0.1:8001            # the hub's Tiled (loopback or compose network)
    F2W_HUB_TILED_KEY_FILE=/path/to/key                # the F2W service principal's API key, mode 0600, your uid
    F2W_HUB_TILED_TAG=fair2wise-kg                     # a tag the service principal owns (and may write)
    F2W_HUB_READER=staff:staff                         # a dictionary user who reads that tag
    F2W_HUB_OTHER=admin:admin                          # a second principal that can add private links

    python -m pytest tests/api_wiring/test_local_publication_hub_live.py -q
"""
import os
from pathlib import Path

import pytest
import requests

from app.api import local_publication as lp
from app.api.operations import build_operations
from app.modules.contracts.errors import ContractError, ErrorCode
from app.modules.contracts.jobs import JobState
from app.modules.graph.snapshot import SnapshotRequest, create_snapshot
from app.modules.schema.registry import SchemaRegistry
from app.modules.security.authorization import DeploymentSettings
from tests.snapshots.snapshot_fakes import COMMIT, INPUTS

URL = os.environ.get("F2W_HUB_TILED_URL", "").rstrip("/")
KEY_FILE = os.environ.get("F2W_HUB_TILED_KEY_FILE", "")
TAG = os.environ.get("F2W_HUB_TILED_TAG", "")
READER = os.environ.get("F2W_HUB_READER", "")
OTHER = os.environ.get("F2W_HUB_OTHER", "")

pytestmark = pytest.mark.skipif(not (URL and KEY_FILE and TAG), reason="F2W_HUB_TILED_* is not set")


def _login(pair: str) -> dict[str, str]:
    user, password = pair.split(":", 1)
    resp = requests.post(f"{URL}/api/v1/auth/provider/dictionary/token", data={"username": user, "password": password},
                         timeout=10)
    resp.raise_for_status()
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _gql(headers: dict[str, str], query: str, variables: dict | None = None) -> dict:
    resp = requests.post(f"{URL}/api/graphql", json={"query": query, "variables": variables or {}}, headers=headers,
                         timeout=20)
    body = resp.json()
    assert not body.get("errors"), body["errors"]
    return body["data"]


@pytest.fixture(scope="module")
def published(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("hub")
    settings = DeploymentSettings(profile="local", writer_identity="f2w-writer", tiled_target=URL)
    environ = {"F2W_DEPLOYMENT_PROFILE": "local", "F2W_TILED_MODE": "external", "F2W_TILED_URL": URL,
               "F2W_TILED_WRITER_SECRET_FILE": KEY_FILE, "F2W_TILED_EXPECTED_VERSION": "0.2.21",
               "F2W_TILED_ACCESS_TAGS": TAG}
    ops = build_operations(settings, tmp_path / "ops")
    wired = lp.install_local_publication(ops, environ=environ, workdir=tmp_path / "work", ops_root=tmp_path / "ops")
    assert wired is not None and wired.target == URL
    create_snapshot(SnapshotRequest(corpus="synthetic", terms_path=INPUTS / "core_dict.terms.json",
                                    storage_kg=wired.storage_kg, terms_ref="inputs/core_dict.terms.json",
                                    code_commit=COMMIT, registry=SchemaRegistry.discover()))
    ctx = ops.cli_context()
    handle = ops.submit_publication(ctx, "synthetic/v1", URL)
    assert ops.jobs.work_one("w1") == (handle.job_id, JobState.AWAITING_REVIEW)
    plan = ops.current_plan(ctx, handle.job_id)
    ops.approve_publication(ctx, handle.job_id, plan.plan_sha256)
    assert ops.jobs.work_one("w1") == (handle.job_id, JobState.SUCCEEDED)
    import json
    graph = json.loads((wired.storage_kg / "synthetic" / "v1" / "graph.json").read_text(encoding="utf-8"))
    return {"names": {t["name"] for t in graph["things"]}, "wired": wired, "ops": ops, "ctx": ctx}


def _names(headers):
    rows = _gql(headers, "{ entities(limit: 1000, offset: 0) { id name entityType } }")["entities"]
    return {r["name"] for r in rows}


def test_the_bundle_is_published_with_the_service_key(published):
    key = Path(KEY_FILE).read_text().strip()
    assert published["names"] and published["names"] <= _names({"Authorization": f"Apikey {key}"})


@pytest.mark.skipif(not READER, reason="F2W_HUB_READER is not set")
def test_a_hub_user_who_reads_the_tag_sees_the_bundle(published):
    assert published["names"] <= _names(_login(READER))


def test_an_unauthenticated_caller_sees_nothing(published):
    assert not (published["names"] & _names({}))


@pytest.mark.skipif(not OTHER, reason="F2W_HUB_OTHER is not set")
def test_a_second_principals_private_link_is_not_deleted_by_f2w(published):
    """deleteEntity cascades into links F2W cannot read; the 0.2.21 client refuses the delete."""
    key = Path(KEY_FILE).read_text().strip()
    f2w = {"Authorization": f"Apikey {key}"}
    other = _login(OTHER)
    rows = _gql(f2w, "{ entities(limit: 1000, offset: 0) { id name properties } }")["entities"]
    target = next(r for r in rows if r["name"] in published["names"])
    mine = _gql(other, 'mutation { createEntity(input: {entityType: "T", name: "other-own"}) { id } }')["createEntity"]["id"]
    link = _gql(other, "mutation($i: CreateLinkInput!) { createLink(input: $i) { id accessTags } }",
                {"i": {"subjectId": mine, "predicate": "other:cites", "objectId": target["id"]}})["createLink"]
    assert link["accessTags"] and link["accessTags"][0].startswith("user:")
    seen = _gql(f2w, "query($i: ID!) { links(objectId: $i) { id } }", {"i": target["id"]})["links"]
    assert link["id"] not in {x["id"] for x in seen}, "the blind spot: F2W's own scan cannot see this link"
    client = published["wired"].save_provider._client
    props = target["properties"]
    from app.modules.graph.identity_adapter import GRAPH_KEY, OWNER_KEY
    with pytest.raises(ContractError) as refused:
        client.delete_entity({"id": target["id"], "properties": props}, props[GRAPH_KEY])
    assert refused.value.code is ErrorCode.DENIED
    still = _gql(other, "query($i: ID!) { links(objectId: $i) { id } }", {"i": target["id"]})["links"]
    assert link["id"] in {x["id"] for x in still}, "the second principal's link survived"
    assert OWNER_KEY in props
