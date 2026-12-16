"""Tiled graph write shapes (``accessTags`` 0.2.23, ``accessBlob`` 0.2.18 / the ALS dev build): payloads, tag validation,
schema detection, the per-profile version guard, error mapping and the blind cascade."""
import logging

import pytest

from app.modules.contracts.errors import ContractError, ErrorCode
from app.modules.deployment import tiled_config as tc
from app.modules.graph.backends import tiled_dialect as td
from app.modules.graph.backends.tiled_mutations import TiledMutationClient

DEV_BUILD = "0.2.11.dev104+gb190747be"


class _Resp:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status

    def json(self):
        return self._body


class _Session:
    """Records every request; answers the version probe, the schema probe and the mutations."""

    def __init__(self, version="0.2.23", shape="tags", mutation=None):
        self.version, self.shape, self.mutation = version, shape, mutation
        self.posts, self.gets, self.schema_probes = [], [], 0

    def get(self, url, **kw):
        self.gets.append(url)
        return _Resp({"library_version": self.version})

    def post(self, url, json=None, **kw):
        if "__type" in json["query"]:
            self.schema_probes += 1
            fields = ["predicate", "accessTags"] if self.shape == "tags" else ["predicate", "accessBlob"]
            return _Resp({"data": {"__type": {"inputFields": [{"name": f} for f in fields]}}})
        self.posts.append(json)
        return _Resp(self.mutation or {"data": {"createEntity": {"id": "e1"}, "createLink": {"id": "l1"},
                                                 "updateEntity": {"id": "e1"}, "deleteEntity": True,
                                                 "links": []}})


def _client(session, profile="local", blind=False):
    return TiledMutationClient("http://tiled:8000", profile="local", credential="key", session=session,
                               build=tc.profile_build(profile), blind_cascade=blind)


def test_tags_shape_sends_tags_only_and_no_access_field_on_updates():
    t = td.TAGS
    assert t.access_input({}) == {} and t.update_input({"tags": ["fair2wise-kg"]}) == {}
    assert t.access_input({"tags": ["fair2wise-kg"]}) == {"accessTags": ["fair2wise-kg"]}
    assert t.link_fields.endswith("accessTags")


def test_blob_shape_sends_the_blob_everywhere_and_requires_it_on_updates():
    b = td.BLOB
    assert b.access_input({}) == {"accessBlob": {}} and b.update_input({}) == {"accessBlob": {}}
    assert b.access_input({"tags": ["a"]}) == {"accessBlob": {"tags": ["a"]}}
    assert b.link_fields.endswith("accessBlob")


@pytest.mark.parametrize("bad", ["public", "user:alice", "service:abc", "has space", "", "x" * 80, "Public"])
def test_tags_f2w_cannot_apply_are_refused(bad):
    with pytest.raises(ContractError) as exc:
        td.validate_tags([bad])
    assert exc.value.code is ErrorCode.INVALID_INPUT


def test_tags_shape_refuses_blob_keys_it_cannot_carry():
    with pytest.raises(ContractError):
        td.TAGS.access_input({"tags": ["a"], "owner": "x"})


def test_shape_comes_from_the_introspected_fields_and_nothing_else_is_accepted():
    assert td.shape_from_fields(["predicate", "accessTags"]) is td.TAGS
    assert td.shape_from_fields(["accessBlob", "predicate"]) is td.BLOB
    for fields in (["predicate"], ["accessTags", "accessBlob"]):
        with pytest.raises(ContractError, match="unrecognised"):
            td.shape_from_fields(fields)


def test_client_posts_the_tags_shape_and_confirms_the_server_once():
    s = _Session()
    c = _client(s)
    c.create_entity(entity_type="T", name="n", uri="u", properties={"k": 1}, access_blob={"tags": ["fair2wise-kg"]})
    c.create_link(subject_id="a", predicate="p", object_id="b", properties={}, access_blob={})
    inputs = [p["variables"]["i"] for p in s.posts]
    assert inputs[0]["accessTags"] == ["fair2wise-kg"] and "accessBlob" not in inputs[0]
    assert "accessTags" not in inputs[1] and "accessBlob" not in inputs[1]
    assert s.gets == ["http://tiled:8000/api/v1/"] and s.schema_probes == 1, "version and schema are confirmed once"


def test_the_dev_build_is_accepted_by_family_and_written_in_the_blob_shape(caplog):
    s = _Session(version=DEV_BUILD, shape="blob")
    c = _client(s, profile="als-dev")
    c.create_entity(entity_type="T", name="n", uri="u", properties={}, access_blob={"tags": ["t"]})
    c.set_entity_uri({"id": "e1", "properties": _owned()}, "g", "u2", {})
    assert s.posts[0]["variables"]["i"]["accessBlob"] == {"tags": ["t"]}
    assert s.posts[1]["variables"]["i"] == {"uri": "u2", "accessBlob": {}}, "the blob shape requires it on updates"
    assert c.shape is td.BLOB and not caplog.records, "the measured string needs no warning"


def test_a_rebuild_of_the_dev_family_is_accepted_and_the_exact_string_is_logged(caplog):
    s = _Session(version="0.2.11.dev107+gaaaaaaaaa", shape="blob")
    with caplog.at_level(logging.WARNING):
        _client(s, profile="als-dev").create_entity(entity_type="T", name="n", uri="u", properties={}, access_blob={})
    assert any("0.2.11.dev107+gaaaaaaaaa" in r.getMessage() and DEV_BUILD in r.getMessage() for r in caplog.records)


def test_links_are_read_with_the_servers_own_access_field():
    s = _Session(version=DEV_BUILD, shape="blob")
    c = _client(s, profile="als-dev")
    c.scan_links()
    assert "accessBlob" in s.posts[-1]["query"] and "accessTags" not in s.posts[-1]["query"]
    s2 = _Session()
    _client(s2).scan_links()
    assert "accessTags" in s2.posts[-1]["query"]


@pytest.mark.parametrize("version", ["0.2.21", "0.2.23", "0.2.30"])
def test_the_local_profile_writes_to_any_tiled_in_its_range(version):
    s = _Session(version=version)
    _client(s).scan_links()
    assert "accessTags" in s.posts[-1]["query"]


@pytest.mark.parametrize("profile,version,shape,message", [
    ("local", "0.2.18", "tags", "runs 0.2.18; F2W is configured for >=0.2.21,<0.3"),
    ("local", "0.3.0", "tags", "runs 0.3.0; F2W is configured for >=0.2.21,<0.3"),
    ("als-dev", "0.2.23", "tags", "runs 0.2.23; F2W is configured for 0.2.11.dev*"),
    ("als-dev", DEV_BUILD, "tags", "has the 'tags' graph schema; this profile requires 'blob'"),
    ("local", "0.2.23", "blob", "has the 'blob' graph schema; this profile requires 'tags'"),
    ("als-prod", "0.2.23", "tags", "has not been measured"),
    ("als-prod", DEV_BUILD, "blob", "has not been measured"),
])
def test_the_profile_guard_refuses_before_any_read_or_write(profile, version, shape, message):
    s = _Session(version=version, shape=shape)
    with pytest.raises(ContractError, match=message.replace("*", r"\*")) as exc:
        _client(s, profile=profile).create_entity(entity_type="T", name="n", uri="u", properties={}, access_blob={})
    assert exc.value.code is ErrorCode.UNAVAILABLE and not s.posts


def test_policy_rejection_is_denied_not_internal():
    s = _Session(mutation={"errors": [{"message": "Access policy rejects access tags: Cannot apply tag to node: "
                                                  "tag='x' is not defined"}]})
    with pytest.raises(ContractError) as exc:
        _client(s).create_entity(entity_type="T", name="n", uri="u", properties={}, access_blob={"tags": ["x"]})
    assert exc.value.code is ErrorCode.DENIED


def _owned():
    from app.modules.graph.identity_adapter import GRAPH_KEY, LITERATURE_OWNER, OWNER_KEY
    return {OWNER_KEY: LITERATURE_OWNER, GRAPH_KEY: "g"}


def test_a_blind_cascade_refuses_delete_entity_and_a_visible_one_keeps_its_scanned_delete():
    row = {"id": "e1", "properties": _owned()}
    s = _Session()
    with pytest.raises(ContractError) as exc:
        _client(s, blind=True).delete_entity(row, "g")
    assert exc.value.code is ErrorCode.DENIED and not s.posts
    _client(_Session(), blind=False).delete_entity(row, "g")   # a managed single-writer server shows the writer every link
