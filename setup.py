"""Build hook for the fair2wise wheel (forge embedding task F3); all metadata lives in pyproject.toml.

The small owner-governed resources that the installed package needs (``config.yml`` and ``storage/schema/**``) stay in
one place in the repository. They are copied into the wheel at build time, as ``f2w/_resources/``, rather than kept as
a second copy under ``app/``. ``f2w.modules.resources`` reads them through ``importlib.resources`` when neither
``F2W_RESOURCE_ROOT`` nor a checkout is available. The 265 MB ``storage/kg`` graphs are never packaged (use
``f2w-fetch-kg``), and neither is ``storage/terminology`` (extraction corpora, not resources).
"""
from __future__ import annotations

from pathlib import Path
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py

ROOT = Path(__file__).resolve().parent
#: Repository paths copied into ``f2w/_resources`` (relative layout kept, so ``storage/schema/x.yaml`` resolves).
PACKAGED_RESOURCES = ("config.yml", "storage/schema")


class BuildWithResources(build_py):
    """``build_py`` that also copies :data:`PACKAGED_RESOURCES` into ``<build_lib>/f2w/_resources``."""

    def run(self) -> None:
        super().run()
        target = Path(self.build_lib) / "f2w" / "_resources"
        for rel in PACKAGED_RESOURCES:
            source = ROOT / rel
            if not source.exists():
                raise FileNotFoundError(f"packaged resource {rel} is missing from the source tree")
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, dest, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
            else:
                shutil.copy2(source, dest)


setup(cmdclass={"build_py": BuildWithResources})
