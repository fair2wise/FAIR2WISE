#!/usr/bin/env python3
"""Launch facade: download the bundled JSON knowledge graphs of one F2W release.

The implementation is ``app/modules/commands/fetch_kg.py``, installed as the console script ``f2w-fetch-kg``. This file
keeps ``python scripts/fetch_kg.py ...`` working in a checkout and re-exports the module's names; patch the canonical
module, not this one.
"""
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:  # checkout-only launch; app/ is not on sys.path
    sys.path.insert(0, str(_REPO_ROOT))

from app.modules.commands import fetch_kg as _impl  # noqa: E402

globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})

if __name__ == "__main__":
    sys.exit(_impl.main())
