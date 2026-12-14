"""T20B: Tiled managed/external configuration rules (no server needed)."""
import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from app.modules.deployment import tiled_config as tc


def _env(**kw):
    return {k: str(v) for k, v in kw.items()}


def test_pin_is_exactly_0221():
    assert tc.PINNED_TILED_VERSION == "0.2.23"
    assert tc.PINNED_TILED_WHEEL_SHA256 == "449bcc3fd0ca8080f521e484798ac2b696d6e072b7817ea8aa1271cf4d53cb09"


@pytest.mark.parametrize("profile,url", [("als-dev", "https://tiled-staging.als.lbl.gov"),
                                         ("als-prod", "https://tiled.als.lbl.gov")])
def test_als_profiles_are_external_with_fixed_url(profile, url):
    settings = tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE=profile))
    assert settings.mode == "external" and settings.managed is None
    assert settings.external.url == url
    assert settings.external.require_writer_role == "admin"
    # Trailing slash / case normalize to the same fixed URL.
    same = tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE=profile, F2W_TILED_URL=url.upper() + "/"))
    assert same.external.url == url


def test_als_profile_rejects_other_url_and_managed_mode():
    with pytest.raises(tc.TiledConfigError, match="connects only to"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="als-dev", F2W_TILED_URL="https://tiled.als.lbl.gov"))
    with pytest.raises(tc.TiledConfigError, match="does not allow"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="als-prod", F2W_TILED_MODE="managed"))
    with pytest.raises(tc.TiledConfigError, match="must not configure a managed server"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="als-prod", F2W_TILED_DATA_DIR="/x"))


def test_local_profile_is_managed_on_loopback_8765():
    settings = tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="local"))
    m = settings.managed
    assert settings.mode == "managed" and settings.external is None
    assert (m.host, m.port, str(m.data_dir)) == ("127.0.0.1", 8765, "/var/lib/fair2wise/tiled")
    assert m.owner == tc.OWNER_LOCAL
    with pytest.raises(tc.TiledConfigError, match="F2W_TILED_URL is required"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="local", F2W_TILED_MODE="external"))
    with pytest.raises(tc.TiledConfigError, match="always loopback"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="local", F2W_TILED_URL="http://127.0.0.1:1"))


@pytest.mark.parametrize("url", ["http://tiled:8000", "http://tiled:8000/api/graphql", "http://10.1.2.3:8000",
                                 "http://tiled.hub.svc.cluster.local", "http://127.0.0.1:8001"])
def test_local_external_accepts_a_non_public_tiled(url, tmp_path):
    secret = tmp_path / "key"
    secret.write_text("abc123\n")
    secret.chmod(0o600)
    settings = tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="local", F2W_TILED_MODE="external",
                                           F2W_TILED_URL=url, F2W_TILED_WRITER_SECRET_FILE=secret))
    assert settings.mode == "external" and settings.managed is None
    assert settings.external.require_writer_role is None and settings.external.writer_secret_file == secret


@pytest.mark.parametrize("url", ["https://tiled.als.lbl.gov", "http://tiled-staging.als.lbl.gov:8000",
                                 "https://tiled.example.org", "http://8.8.8.8:8000"])
def test_local_external_refuses_als_and_public_hosts(url):
    with pytest.raises(tc.TiledConfigError):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="local", F2W_TILED_MODE="external", F2W_TILED_URL=url))


def test_local_external_refuses_managed_server_settings():
    with pytest.raises(tc.TiledConfigError, match="must not configure a managed server"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="local", F2W_TILED_MODE="external",
                                    F2W_TILED_URL="http://tiled:8000", F2W_TILED_PORT="8765"))


@pytest.mark.parametrize("url", ["https://tiled.als.lbl.gov", "http://tiled-staging.als.lbl.gov:8000",
                                 "http://10.0.0.5:8765", "http://example.org"])
def test_test_profile_external_accepts_loopback_only(url):
    with pytest.raises(tc.TiledConfigError):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="test", F2W_TILED_MODE="external", F2W_TILED_URL=url))


def test_test_profile_external_loopback():
    settings = tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="test", F2W_TILED_MODE="external",
                                           F2W_TILED_URL="http://127.0.0.1:4321/api/graphql"))
    assert settings.external.url == "http://127.0.0.1:4321"
    assert settings.external.require_writer_role is None


def test_profile_required_and_secret_values_rejected():
    with pytest.raises(tc.TiledConfigError, match="F2W_DEPLOYMENT_PROFILE"):
        tc.load_tiled_settings({})
    with pytest.raises(tc.TiledConfigError, match="secret value"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="als-dev", F2W_TILED_WRITER_SECRET="abc"))


def test_legacy_variables_are_ignored():
    settings = tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="als-dev", TILED_URI="http://127.0.0.1:8765",
                                           TILED_API_KEY="k", F2W_LIVE_TILED="1"))
    assert settings.external.url == "https://tiled-staging.als.lbl.gov"
    assert settings.external.writer_secret_file is None


def test_version_override_must_match_pin():
    with pytest.raises(tc.TiledConfigError, match="pinned"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="als-dev", F2W_TILED_EXPECTED_VERSION="0.2.19"))


def test_managed_config_rejects_non_loopback_and_bad_owner(tmp_path):
    with pytest.raises(tc.TiledConfigError, match="loopback"):
        tc.ManagedTiledConfig(profile="local", data_dir=tmp_path, tiled_python=Path("/x"), host="0.0.0.0")
    with pytest.raises(tc.TiledConfigError, match="test profile"):
        tc.ManagedTiledConfig(profile="local", data_dir=tmp_path, tiled_python=Path("/x"), owner=tc.OWNER_TEST)
    with pytest.raises(tc.TiledConfigError, match="cannot run"):
        tc.ManagedTiledConfig(profile="als-dev", data_dir=tmp_path, tiled_python=Path("/x"))


def test_rendered_server_config_has_no_secrets(tmp_path):
    cfg = tc.ManagedTiledConfig(profile="test", data_dir=tmp_path, tiled_python=Path("/x"), port=0,
                                owner=tc.OWNER_TEST, authn=tc.AuthnSpec())
    rendered = tc.render_server_config(cfg, port=1234, init_catalog=True)
    text = yaml.safe_dump(rendered)
    assert "single_user_api_key" not in text and "secret_keys" not in text and "users_to_passwords" not in text
    assert rendered["authentication"]["allow_anonymous_access"] is False
    assert rendered["uvicorn"] == {"host": "127.0.0.1", "port": 1234}
    assert rendered["catalog"]["uri"] == f"sqlite:///{tmp_path / 'catalog.db'}"
    assert rendered["authentication"]["tiled_admins"] == [{"provider": "f2wtest", "id": "admin"}]
    assert "allow_origins" not in rendered  # no browser origins for local Tiled
    assert tc.render_server_config(cfg, port=1, init_catalog=False)["catalog"]["init_if_not_exists"] is False


def test_secret_file_helpers(tmp_path):
    path = tmp_path / "s" / "writer.key"
    tc.write_private_file(path, "abc123\n")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert tc.read_secret_file(path, alphanumeric=True) == "abc123"
    path.write_text("not-alnum!")
    with pytest.raises(tc.TiledConfigError) as err:
        tc.read_secret_file(path, alphanumeric=True)
    assert "not-alnum" not in str(err.value)
    with pytest.raises(tc.TiledConfigError, match="Cannot read"):
        tc.read_secret_file(tmp_path / "missing")
    assert len(tc.generate_api_key()) == 64 and tc.generate_api_key().isalnum()


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o660, 0o666, 0o601])
def test_secret_file_readable_by_others_is_refused(tmp_path, mode):
    """AUD-15: a group- or world-accessible writer secret never passes, even before it is read."""
    path = tmp_path / "writer.key"
    tc.write_private_file(path, "abc123\n")
    path.chmod(mode)
    with pytest.raises(tc.TiledConfigError, match="group- or world-accessible") as err:
        tc.read_secret_file(path, alphanumeric=True)
    assert "abc123" not in str(err.value) and f"{mode:04o}" in str(err.value)
    with pytest.raises(tc.TiledConfigError):
        tc.check_private_file(path)


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_secret_file_private_modes_pass(tmp_path, mode):
    path = tmp_path / "writer.key"
    tc.write_private_file(path, "abc123\n")
    path.chmod(mode)
    tc.check_private_file(path)
    assert tc.read_secret_file(path, alphanumeric=True) == "abc123"


def test_secret_file_owned_by_another_uid_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "writer.key"
    tc.write_private_file(path, "abc123\n")
    monkeypatch.setattr(tc.os, "getuid", lambda: path.stat().st_uid + 1)
    with pytest.raises(tc.TiledConfigError, match="owned by uid"):
        tc.read_secret_file(path)


def test_secret_file_must_be_a_regular_file(tmp_path):
    with pytest.raises(tc.TiledConfigError, match="not a regular file"):
        tc.check_private_file(tmp_path)
    link = tmp_path / "link.key"
    tc.write_private_file(tmp_path / "real.key", "abc123\n")
    link.symlink_to(tmp_path / "real.key")
    tc.check_private_file(link)  # a link to a private regular file is fine (/run/secrets mounts)
    assert tc.read_secret_file(link, alphanumeric=True) == "abc123"


def test_generated_local_writer_key_satisfies_the_rule(tmp_path):
    path = tmp_path / "secrets" / "writer.key"
    tc.write_private_file(path, tc.generate_api_key() + "\n")
    tc.check_private_file(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and path.stat().st_uid == os.getuid()


def test_authn_spec_validation():
    with pytest.raises(tc.TiledConfigError):
        tc.AuthnSpec(users=("a",), admins=("b",))
    assert json.dumps(tc.AuthnSpec().__dict__)  # serializable, no secrets


def test_access_tags_render_tag_based_policy(tmp_path):
    tags = {"tags": {"t": {"users": [{"name": "reader", "scopes": ["read:metadata"]}]}}}
    cfg = tc.ManagedTiledConfig(profile="test", data_dir=tmp_path, tiled_python=Path("/x"), port=0,
                                owner=tc.OWNER_TEST, authn=tc.AuthnSpec(access_tags=tags))
    rendered = tc.render_server_config(cfg, port=1, init_catalog=True)
    policy = rendered["access_control"]
    assert policy["access_policy"].endswith(":TagBasedAccessPolicy")
    assert "tags_db" not in policy["args"], "0.2.23 keeps tags in the catalog database"
    plain = tc.ManagedTiledConfig(profile="test", data_dir=tmp_path, tiled_python=Path("/x"), port=0,
                                  owner=tc.OWNER_TEST, authn=tc.AuthnSpec())
    assert "access_control" not in tc.render_server_config(plain, port=1, init_catalog=True)


def test_private_file_is_0600_independent_of_umask_and_setgid_parent(tmp_path, monkeypatch):
    """First-start key creation (observed 0660 on a setgid hostPath): mode never depends on umask or directory."""
    import os

    parent = tmp_path / "secrets"
    parent.mkdir()
    parent.chmod(0o2777)
    real_open = os.open
    # A hostile environment: even the open() mode is wide; only the explicit fchmod/chmod can fix it.
    monkeypatch.setattr(os, "open", lambda p, f, m=0o777, **kw: real_open(p, f, 0o660, **kw))
    monkeypatch.setattr(type(parent), "chmod", lambda self, mode, **kw: None)  # by-path chmod disabled too
    old = os.umask(0)
    try:
        path = parent / "writer.key"
        tc.write_private_file(path, "abc123\n", exclusive=True)
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_exclusive_private_file_never_truncates_an_existing_key(tmp_path):
    path = tmp_path / "writer.key"
    tc.write_private_file(path, "first\n", exclusive=True)
    with pytest.raises(FileExistsError):
        tc.write_private_file(path, "second\n", exclusive=True)
    assert path.read_text(encoding="utf-8") == "first\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_the_local_external_tiled_is_in_the_supported_range_only(tmp_path):
    secret = tmp_path / "k"
    secret.write_text("abc123\n")
    secret.chmod(0o600)
    local = _env(F2W_DEPLOYMENT_PROFILE="local", F2W_TILED_MODE="external", F2W_TILED_URL="http://tiled:8000",
                 F2W_TILED_WRITER_SECRET_FILE=secret)
    for accepted in ("0.2.21", "0.2.23", "0.2.24"):
        settings = tc.load_tiled_settings({**local, "F2W_TILED_EXPECTED_VERSION": accepted})
        assert settings.external.expected_version == accepted
    assert tc.load_tiled_settings(local).external.expected_version == "0.2.23", "the pin is the default"
    for other in ("0.2.18", "0.2.20", "0.3.0", "0.2.24rc1", "0.2.24.dev3"):
        with pytest.raises(tc.TiledConfigError, match="pinned to >=0.2.21,<0.3"):
            tc.load_tiled_settings({**local, "F2W_TILED_EXPECTED_VERSION": other})
    with pytest.raises(tc.TiledConfigError, match="pinned to 0.2.11.dev"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="als-dev", F2W_TILED_EXPECTED_VERSION="0.2.18"))


def test_each_profile_has_its_own_tiled_build():
    assert tc.profile_build("local").version == tc.profile_build("test").version == "0.2.23"
    dev = tc.profile_build("als-dev")
    assert dev.family and dev.version == "0.2.11.dev" and dev.shape == "blob"
    assert dev.accepts("0.2.11.dev104+gb190747be") and dev.accepts("0.2.11.dev107+gother")
    assert not dev.accepts("0.2.11") and not dev.accepts("0.2.23") and not dev.accepts("0.2.18")
    assert tc.profile_build("als-prod").version is None and not tc.profile_build("als-prod").accepts("0.2.23")
    assert tc.profile_build("nope").version is None
    local = tc.profile_build("local")
    assert all(local.accepts(v) for v in ("0.2.21", "0.2.22", "0.2.23", "0.2.30", "0.2.23+local", "0.2.21.0"))
    assert not any(local.accepts(v) for v in ("0.2.20", "0.2.18", "0.3", "0.3.0", "1.0.0", "0.2.24rc1",
                                                "0.2.24.dev3", "", "junk"))
    assert local.describe() == ">=0.2.21,<0.3" and dev.describe() == "0.2.11.dev*"


def test_central_profiles_load_with_their_own_expectation(tmp_path):
    """als-prod must still load (the image starts); its refusal happens at connect."""
    for profile, expected in (("als-dev", "0.2.11.dev"), ("als-prod", "")):
        settings = tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE=profile))
        assert settings.external.expected_version == expected
    with pytest.raises(tc.TiledConfigError, match="pinned to 0.2.11.dev"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="als-dev", F2W_TILED_EXPECTED_VERSION="0.2.23"))
    with pytest.raises(tc.TiledConfigError, match="not measured"):
        tc.load_tiled_settings(_env(F2W_DEPLOYMENT_PROFILE="als-prod", F2W_TILED_EXPECTED_VERSION="0.2.23"))
