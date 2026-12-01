"""Tiled 0.2.21 graph writes (accessTags): payloads, tag validation, error mapping, the blind cascade."""
import pytest

from app.modules.contracts.errors import ContractError, ErrorCode
from app.modules.graph.backends import tiled_dialect as td
from app.modules.graph.backends.tiled_mutations import TiledMutationClient


class _Resp:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status

    def json(self):
        return self._body


class _Session:
    """Records every request; answers the version probe and the mutations."""

    def __init__(self, version="0.2.21", mutation=None):
        self.version, self.mutation, self.posts, self.gets = version, mutation, [], []

    def get(self, url, **kw):
        self.gets.append(url)
        return _Resp({"library_version": self.version})

    def post(self, url, json=None, **kw):
        self.posts.append(json)
        return _Resp(self.mutation or {"data": {"createEntity": {"id": "e1"}, "createLink": {"id": "l1"},
                                                 "updateEntity": {"id": "e1"}, "deleteEntity": True}})


def _client(session, blind=False, expected="0.2.21"):
    return TiledMutationClient("http://tiled:8000", profile="local", credential="key", session=session,
                               expected_version=expected, blind_cascade=blind)


def test_tags_only_and_no_access_field_on_updates():
    assert td.access_input({}) == {}
    assert td.access_input({"tags": ["fair2wise-kg"]}) == {"accessTags": ["fair2wise-kg"]}
    assert td.LINK_FIELDS.endswith("accessTags") and "accessBlob" not in td.LINK_FIELDS


@pytest.mark.parametrize("bad", ["public", "user:alice", "service:abc", "has space", "", "x" * 80, "Public"])
def test_tags_f2w_cannot_apply_are_refused(bad):
    with pytest.raises(ContractError) as exc:
        td.validate_tags([bad])
    assert exc.value.code is ErrorCode.INVALID_INPUT


def test_blob_keys_it_cannot_carry_are_refused():
    with pytest.raises(ContractError):
        td.access_input({"tags": ["a"], "owner": "x"})


def test_client_posts_access_tags():
    s = _Session()
    c = _client(s)
    c.create_entity(entity_type="T", name="n", uri="u", properties={"k": 1}, access_blob={"tags": ["fair2wise-kg"]})
    c.create_link(subject_id="a", predicate="p", object_id="b", properties={}, access_blob={})
    inputs = [p["variables"]["i"] for p in s.posts]
    assert inputs[0]["accessTags"] == ["fair2wise-kg"] and "accessBlob" not in inputs[0]
    assert "accessTags" not in inputs[1] and "accessBlob" not in inputs[1]
    assert s.gets == ["http://tiled:8000/api/v1/"], "the version is confirmed once"


def test_client_refuses_to_write_to_another_version():
    c = _client(_Session(version="0.2.18"))
    with pytest.raises(ContractError, match="runs 0.2.18; F2W is configured for 0.2.21"):
        c.create_entity(entity_type="T", name="n", uri="u", properties={}, access_blob={})


def test_policy_rejection_is_denied_not_internal():
    s = _Session(mutation={"errors": [{"message": "Access policy rejects access tags: Cannot apply tag to node: "
                                                  "tag='x' is not defined"}]})
    with pytest.raises(ContractError) as exc:
        _client(s).create_entity(entity_type="T", name="n", uri="u", properties={},
                                                  access_blob={"tags": ["x"]})
    assert exc.value.code is ErrorCode.DENIED


def test_a_blind_cascade_refuses_delete_entity_and_a_visible_one_keeps_its_scanned_delete():
    from app.modules.graph.identity_adapter import GRAPH_KEY, LITERATURE_OWNER, OWNER_KEY
    row = {"id": "e1", "properties": {OWNER_KEY: LITERATURE_OWNER, GRAPH_KEY: "g"}}
    s = _Session()
    with pytest.raises(ContractError) as exc:
        _client(s, blind=True).delete_entity(row, "g")
    assert exc.value.code is ErrorCode.DENIED and not s.posts
    _client(_Session(), blind=False).delete_entity(row, "g")   # a managed single-writer server shows the writer every link
