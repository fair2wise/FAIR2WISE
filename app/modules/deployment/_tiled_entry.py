"""Tiled server launcher run by the *isolated Tiled interpreter*, never imported by F2W.

:mod:`.tiled_lifecycle` executes this file as ``<tiled-python> -I _tiled_entry.py ...``
with a scrubbed environment. ``-I`` keeps the app's checkout and site-packages off
``sys.path``, so the file must use only the standard library and ``tiled``.

Why not ``tiled serve config``: that command prints an ``?api_key=...`` URL to
stderr unless the key is passed as ``--api-key`` on the command line, where any local
user can read it with ``ps`` (``tiled/commandline/_serve.py:723-729``). This launcher
reads the key and authentication secrets from files, injects them into the parsed
configuration, and starts uvicorn without printing them.

``--compile-tags SRC --catalog-db PATH`` compiles access-tag definitions (JSON) into the catalog database
``TagBasedAccessPolicy`` reads (Tiled 0.2.21 keeps tags in the catalog and has no CLI for this), then exits. It creates the
tag tables of a catalog that does not exist yet; the server's own start-up initialisation then completes it.

Exit codes: 3 = installed tiled is not the expected version; 4 = configuration rejected.
"""

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys
from typing import NoReturn

EXIT_UNSUPPORTED_VERSION = 3
EXIT_CONFIG = 4


def _read(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


def main(argv: Sequence[str] | None = None) -> int:
    """Validate the version, load configuration and secrets, and serve until terminated."""
    parser = argparse.ArgumentParser(prog="f2w-tiled-entry")
    parser.add_argument("--config")
    parser.add_argument("--expected-version", required=True)
    parser.add_argument("--instance", required=True, help="ownership nonce (not secret)")
    parser.add_argument("--api-key-file")
    parser.add_argument("--authn-secrets-file")
    parser.add_argument("--compile-tags")
    parser.add_argument("--catalog-db")
    args = parser.parse_args(argv)

    import tiled

    if tiled.__version__ != args.expected_version:
        print(  # noqa: T201 - protocol line the supervisor parses; stdlib-only script, no project logger
            f"F2W_TILED_ERROR unsupported_version installed={tiled.__version__} "
            f"expected={args.expected_version}",
            file=sys.stderr,
            flush=True,
        )
        return EXIT_UNSUPPORTED_VERSION
    if args.compile_tags:
        return _compile_tags(args.compile_tags, args.catalog_db)
    if not args.config:
        parser.error("--config is required")

    from tiled.config import Config
    from tiled.utils import parse

    conf = parse(Path(args.config))
    auth = conf.setdefault("authentication", {})
    if args.api_key_file:
        auth["single_user_api_key"] = _read(args.api_key_file)
    if args.authn_secrets_file:
        data = json.loads(_read(args.authn_secrets_file))
        auth["secret_keys"] = list(data["secret_keys"])
        for provider in auth.get("providers") or []:
            if provider.get("provider") == data["provider"]:
                provider.setdefault("args", {})["users_to_passwords"] = dict(data["users_to_passwords"])
    try:
        config = Config.model_validate(conf)
    except Exception as exc:  # pydantic ValidationError; message names fields, not values
        print(  # noqa: T201 - protocol line the supervisor parses
            f"F2W_TILED_ERROR config_invalid {type(exc).__name__}", file=sys.stderr, flush=True
        )
        return EXIT_CONFIG

    from tiled.commandline._serve import _setup_log_config
    from tiled.server.app import build_app_from_config
    import uvicorn

    host = config.uvicorn.get("host", "127.0.0.1")
    port = int(config.uvicorn.get("port", 8765))
    web_app = build_app_from_config(config)
    print(  # noqa: T201 - protocol line the supervisor parses
        f"F2W_TILED_LAUNCH version={tiled.__version__} host={host} port={port} instance={args.instance}",
        file=sys.stderr,
        flush=True,
    )
    uvicorn.run(web_app, host=host, port=port, log_config=_setup_log_config(None, True))
    return 0


def _compile_tags(source: str | Path, catalog_db: str | Path) -> int:
    import asyncio

    from tiled.access_control.access_tags import AccessTagsCompiler
    from tiled.access_control.scopes import ALL_SCOPES
    from tiled.server.settings import DatabaseSettings

    def no_groups(name: str) -> NoReturn:
        raise KeyError(name)

    async def compile_() -> None:
        compiler = AccessTagsCompiler(ALL_SCOPES, json.loads(_read(source)),
                                      DatabaseSettings(uri=f"sqlite+aiosqlite:///{catalog_db}"), no_groups)
        compiler.load_tag_config()
        await compiler.compile()

    asyncio.run(compile_())
    return 0


if __name__ == "__main__":
    sys.exit(main())
