"""Chemical‑formula validation helpers.

Dependencies
------------
pymatgen>=2025.5
mp-api>=0.42          # pip install mp-api
export MP_API_KEY='your‑key'  # or pass explicitly
"""
from __future__ import annotations

import functools
import logging
import os
import re
from typing import Any

from mp_api.client import MPRester
from pymatgen.core.composition import Composition

logger = logging.getLogger(__name__)

class ChemicalFormulaValidator:
    """Parse, normalise and optionally cross‑check a chemical formula."""

    _REDUCE_PATTERN = re.compile(r"\s+")

    def __init__(self, api_key: str | None = None, timeout: int = 60, *, read_environment: bool = True):
        """``read_environment=False`` never reads ``MP_API_KEY`` (an embedding host passes the key or none)."""
        self.api_key = api_key or (os.getenv("MP_API_KEY") if read_environment else None)
        self.timeout = timeout
        self._mp_disabled = False

    # -------------------------- public helpers --------------------------- #

    def validate(self, raw: str) -> dict[str, Any]:
        """Validate *raw* formula text.

        Returns:
            A dict::

                {
                  "input": original string,
                  "canonical": Hill‑ordered formula,  # None if unparsable
                  "mp_hits": int,                    # ‑1 if MP lookup skipped/failed
                  "status": "ok" | "corrected" | "invalid",
                  "error": str | None
                }
        """
        cleaned = self._REDUCE_PATTERN.sub("", raw)
        result = {
            "input": raw,
            "canonical": None,
            "mp_hits": -1,
            "status": "invalid",
            "error": None,
        }

        # ---------- 1. fast local parse ---------- #
        try:
            comp = Composition(cleaned)
            # Hill system canonical representation
            result["canonical"] = comp.formula
            status = "ok" if cleaned == comp.formula else "corrected"
            result["status"] = status
        except Exception as exc:          # noqa: BLE001 - formula parser may raise anything; reported as parse-error in the result
            result["error"] = f"parse‑error: {exc}"
            return result                 # short‑circuit

        # ---------- 2. Materials Project cross‑check (optional) ---------- #
        if self.api_key and not self._mp_disabled:
            try:
                result["mp_hits"] = self._query_mp(result["canonical"])
                if result["mp_hits"] == 0 and status == "ok":
                    # syntactically valid but not in MP → still suspicious
                    result["status"] = "invalid"
            except Exception as exc:      # noqa: BLE001 - Materials Project lookup is optional; failure disables it for this run and is logged
                logger.warning("MP lookup failed; skipping Materials Project checks for this run: %s", exc)
                self._mp_disabled = True
                result["error"] = f"mp-error: {exc}"

        return result

    # -------------------------- internals --------------------------- #

    @functools.cache
    def _query_mp(self, formula: str) -> int:
        """Return number of MP materials matching *formula*."""
        with MPRester(self.api_key) as mpr:
            docs = mpr.materials.summary.search(
                formula=formula,
                fields=["material_id"],
                num_chunks=1,
                chunk_size=20,
            )  # fast & light
        return len(docs)
