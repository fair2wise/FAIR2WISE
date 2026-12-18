"""The environment an operator command sees from a bare ``kubectl exec`` or ``docker exec``.

The image supervisor gives the app's processes the values of the image profile (``/etc/fair2wise/profile.json``: ``env`` and
``locked_env``), such as ``F2W_WORKDIR`` and ``F2W_LIBRARY_DIR``. A process started by ``exec`` does not inherit them, so an
operator command that needs a directory (``f2w-library-backfill``, ``f2w-library-import``, ``f2w-doctor``) completes its environment from the profile
first: a variable that is set and not blank always wins, and a missing or unreadable profile changes nothing.
"""
from __future__ import annotations

from collections.abc import Mapping, MutableMapping
import json
import os
from pathlib import Path

#: The image profile the supervisor reads (``F2W_PROFILE_FILE`` overrides the path, as for the app's tracing).
PROFILE_FILE_ENV = "F2W_PROFILE_FILE"
DEFAULT_PROFILE_FILE = "/etc/fair2wise/profile.json"


def profile_environ(environ: Mapping[str, str], *, default_path: str | None = None) -> dict[str, str]:
    """``environ`` completed with what the image supervisor gives its children, read from the image profile.

    A process started by ``kubectl exec`` or ``docker exec`` does not inherit the supervisor's environment, so
    the profile's ``locked_env`` and ``env`` (the same two maps the supervisor applies) are the fallback for
    names the process does not set; a non-blank variable always wins. The file is ``F2W_PROFILE_FILE`` when set,
    else ``default_path``; a missing or unreadable file changes nothing.

    Args:
        environ: The process environment.
        default_path: Profile path used when ``F2W_PROFILE_FILE`` is unset (``None``: read nothing).

    Returns:
        A new mapping; never contains anything the profile and ``environ`` do not.
    """
    path = str(environ.get(PROFILE_FILE_ENV) or "").strip() or default_path
    merged = dict(environ)
    if not path:
        return merged
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return merged
    if not isinstance(data, dict):
        return merged
    for key in ("env", "locked_env"):
        block = data.get(key)
        if not isinstance(block, dict):
            continue
        for name, value in block.items():
            if isinstance(name, str) and isinstance(value, str) and not str(merged.get(name) or "").strip():
                merged[name] = value
    return merged


def apply_profile_environment(environ: MutableMapping[str, str] | None = None) -> None:
    """Complete ``environ`` (the process environment by default) from the image profile, in place.

    Args:
        environ: The mapping to complete; ``os.environ`` when ``None``.
    """
    target = os.environ if environ is None else environ
    for name, value in profile_environ(target, default_path=DEFAULT_PROFILE_FILE).items():
        if not str(target.get(name) or "").strip():
            target[name] = value
