"""The ALS dev Tiled build (``splash_tiled:inherited_access``, 0.2.18 schema shape) driven by the real client.

Env-gated like the hub live test: set ``F2W_DEV_BUILD_TILED_URL`` (a loopback server started from that image or
from its ``tiled`` package, ``tiled serve catalog --temp --api-key KEY``) and ``F2W_DEV_BUILD_TILED_KEY``. The client
carries the ``als-dev`` build, so this checks the prefix guard, the introspected ``accessBlob`` shape on writes, updates
and link reads, and the refusal of a mismatched profile.
"""
import os

import pytest
import requests

from app.modules.contracts.errors import ContractError
from app.modules.deployment.tiled_config import profile_build
from app.modules.graph.backends.tiled_mutations import TiledMutationClient
from app.modules.graph.identity_adapter import GRAPH_KEY, LITERATURE_OWNER, OWNER_KEY

URL, KEY = os.environ.get("F2W_DEV_BUILD_TILED_URL"), os.environ.get("F2W_DEV_BUILD_TILED_KEY")
pytestmark = pytest.mark.skipif(not (URL and KEY), reason="F2W_DEV_BUILD_TILED_* is not set")

OWNED = {OWNER_KEY: LITERATURE_OWNER, GRAPH_KEY: "g"}


def _client(profile):
    return TiledMutationClient(URL, profile="local", credential=KEY, session=requests.Session(),
                               build=profile_build(profile), blind_cascade=True)


def test_the_dev_profile_writes_updates_and_reads_in_the_blob_shape():
    c = _client("als-dev")
    a = c.create_entity(entity_type="T", name="a", uri="u:a", properties=dict(OWNED), access_blob={"tags": ["x"]})
    b = c.create_entity(entity_type="T", name="b", uri="u:b", properties=dict(OWNED), access_blob={})
    link = c.create_link(subject_id=a, predicate="p", object_id=b, properties={}, access_blob={"tags": ["x"]})
    assert c.shape.name == "blob"
    row = next(r for r in c.scan_links() if r["id"] == link)
    assert row["accessBlob"] == {"tags": ["x"]}
    entity = next(r for r in c.scan_entities() if r["id"] == a)
    c.set_entity_uri(entity, "g", "u:a2", {"tags": ["x"]})       # 0.2.18 updates need the access field
    assert next(r for r in c.scan_entities() if r["id"] == a)["uri"] == "u:a2"
    with pytest.raises(ContractError, match="DENIED|blind|refus|retired"):
        c.delete_entity(entity, "g")                                # external client: the cascade is blind


def test_a_profile_that_does_not_match_the_server_is_refused_before_any_write():
    for profile, message in (("local", "runs 0.2.11"), ("als-prod", "has not been measured")):
        with pytest.raises(ContractError, match=message):
            _client(profile).create_entity(entity_type="T", name="x", uri="u:x", properties={}, access_blob={})
