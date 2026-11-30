"""als-hub-dev: the ``:local`` publication gate and the writer credential over an external, non-public Tiled."""
from pathlib import Path

import pytest

from app.api import local_publication as lp
from app.api.local_save import credential_provider
from app.modules.deployment.tiled_config import ExternalTiledConfig, ManagedTiledConfig, TiledConfigError
from app.modules.security.authorization import DeploymentSettings

HUB = "http://tiled:8000"


def _secret(tmp_path: Path, text: str = "abc123def456") -> Path:
    path = tmp_path / "tiled_writer"
    path.write_text(text + "\n")
    path.chmod(0o600)
    return path


def _settings(profile="local", target=HUB):
    return DeploymentSettings(profile=profile, writer_identity="f2w-writer", tiled_target=target)


def test_external_tiled_is_the_one_gate_target(tmp_path):
    ext = ExternalTiledConfig(profile="local", url=HUB, writer_secret_file=_secret(tmp_path))
    assert lp.local_tiled_target(_settings(), ext) == HUB
    assert lp.local_publication_gate(_settings(), ext).allows(HUB)
    assert not lp.local_publication_gate(_settings(), ext).allows("http://other:8000")
    assert lp.local_tiled_target(_settings(target="http://other:8000"), ext) is None  # not the deployment's Tiled


def test_external_tiled_needs_a_writer_secret_file():
    assert lp.local_tiled_target(_settings(), ExternalTiledConfig(profile="local", url=HUB)) is None


def test_external_tiled_is_never_wired_on_an_als_profile(tmp_path):
    ext = ExternalTiledConfig(profile="als-dev", url="https://tiled-staging.als.lbl.gov",
                              writer_secret_file=_secret(tmp_path))
    assert lp.local_tiled_target(_settings("als-dev", "https://tiled-staging.als.lbl.gov"), ext) is None


def test_credential_is_read_lazily_from_the_secret_file(tmp_path):
    path = _secret(tmp_path, "firstkey123")
    provider = credential_provider(ExternalTiledConfig(profile="local", url=HUB, writer_secret_file=path))
    assert provider() == "firstkey123"
    path.write_text("rotatedkey456\n")
    path.chmod(0o600)
    assert provider() == "rotatedkey456"  # re-read per request, never cached


def test_credential_refuses_a_group_readable_secret(tmp_path):
    path = _secret(tmp_path)
    path.chmod(0o640)
    with pytest.raises(Exception, match="group- or world-accessible"):
        credential_provider(ExternalTiledConfig(profile="local", url=HUB, writer_secret_file=path))()


def test_managed_from_env_returns_the_external_config(tmp_path):
    env = {"F2W_DEPLOYMENT_PROFILE": "local", "F2W_TILED_MODE": "external", "F2W_TILED_URL": HUB,
           "F2W_TILED_WRITER_SECRET_FILE": str(_secret(tmp_path))}
    tiled = lp.managed_tiled_from(env)
    assert isinstance(tiled, ExternalTiledConfig) and not isinstance(tiled, ManagedTiledConfig)
    assert tiled.url == HUB


def test_access_tags_come_from_the_startup_environment():
    assert lp.access_tags_from({}) == () and lp.access_tags_from({"F2W_TILED_ACCESS_TAGS": " a , b ,"}) == ("a", "b")
    for bad in ("public", "user:alice", "a b"):
        with pytest.raises(TiledConfigError):
            lp.access_tags_from({"F2W_TILED_ACCESS_TAGS": bad})
