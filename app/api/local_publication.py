"""Trusted wiring of the ``:local`` image's own publication target (owner decision 2026-11-04, ninth set).

"I want both :local-only publish into container's own tiled, and import exported json through the
existing json-to-tiled import path". The ``:local`` image runs one Tiled on loopback under its
supervisor (``F2W_TILED_PORT``, default 8765). This module is the only place that adds a target to the
H5 publication allowlist, and it adds exactly one: that loopback Tiled, when

* the deployment profile is ``:local`` (never ``test``, never an ALS profile), and
* the managed Tiled the image runs resolves to the very base URL the deployment's settings name
  (the same normalized host and port ``target_in_deployment`` compares against).

Nothing here is reachable from a request, a setting or an environment value that names a *target*:
the environment only chooses the port the image's own managed Tiled listens on, and the result must
equal ``DeploymentSettings.tiled_target`` or nothing is wired and the gate stays empty. Central and ALS
Tiled targets are never in the allowlist (an ALS profile gets an empty gate, whatever the environment
says), and the gate still refuses every other target with 403 (not on this deployment) or 501 (H5).

The writer credential is read the way the managed lifecycle already reads it
(:func:`~app.modules.deployment.tiled_lifecycle.writer_credential`, lazily, per request, from the
private secret file under the Tiled data directory). No new secret path exists and nothing is logged.

External variant (``als-hub-dev`` image, owner decision 2026-11-30): the deployment profile is still ``:local`` but
``F2W_TILED_MODE=external`` names one non-public Tiled service (``F2W_TILED_URL``). It becomes the one gate target
on the same condition (its URL equals ``DeploymentSettings.tiled_target``) and only with a writer secret file
(``F2W_TILED_WRITER_SECRET_FILE``, read lazily per request like the managed key). Nothing else changes.

The UI Save (T18D) is wired lazily on the same condition (owner decision 2026-11-04, tenth set): the
:class:`~.local_save.LocalSaveProvider` built here resolves its target per request from the active
publication pointer, so Save becomes available after the first publication without a restart.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import logging
from pathlib import Path
import time

from ..modules.contracts.context import DeploymentProfile, RequestContext
from ..modules.contracts.json_types import JsonObject
from ..modules.deployment.tiled_config import ExternalTiledConfig, TiledConfigError, load_tiled_settings
from ..modules.f2w_agent.graph_sources import GraphScanner
from ..modules.graph import edit_journal as ej
from ..modules.contracts.errors import ContractError
from ..modules.graph.backends.tiled_dialect import validate_tags
from ..modules.graph.backends.tiled_mutations import TiledMutationClient
from ..modules.graph.imports import tiled_json as tj
from ..modules.graph.snapshot_manifest import SNAPSHOT_ID_RE
from ..modules.jobs.publication import Publication, PublicationDeps
from ..modules.jobs.publish_ports import FrozenSnapshot, IndexRef
from ..modules.jobs.publish_store import PublishStore
from ..modules.jobs.replacement_step import ReplacementPublishStep
from ..modules.jobs.service import JobService
from ..modules.jobs.snapshot_source import DirectorySnapshotSource
from ..modules.provenance.recorder import AuditLog, AuditRecorder
from ..modules.schema.registry import SchemaRegistry
from ..modules.security.authorization import (
    DeploymentSettings,
    local_operator_context,
    verify_approval,
    worker_context,
)
from ..modules.security.tiled_identity import normalize_tiled_target
from .local_save import LocalSaveProvider, LocalTiled, client_options, credential_provider, local_edit_journal
from .operations import F2WOperations, PublicationGate
from .post_extraction import PostExtractionPublisher, noop_rollback_auto_approver, snapshot_freezer

logger = logging.getLogger(__name__)

#: Directory (under the session workdir) of the frozen snapshots this deployment publishes from.
SNAPSHOTS_DIRNAME = "storage_kg"
#: Directory (under the operations root) of importer receipts, leases, release state and persisted plans.
STATE_DIRNAME = "publication-state"
VOCABULARY_REVISION = "local-unversioned"
#: Trusted startup setting: comma-separated Tiled access tags applied to everything F2W publishes (empty: none, so
#: nodes stay private to the writer). The tag must be defined on the server and owned by the writer principal.
ACCESS_TAGS_ENV = "F2W_TILED_ACCESS_TAGS"


def access_tags_from(environ: Mapping[str, str]) -> tuple[str, ...]:
    """The access tags named by ``F2W_TILED_ACCESS_TAGS``.

    Raises:
        TiledConfigError: A tag is malformed, ``public``, or a ``user:``/``service:`` tag.
    """
    raw = str(environ.get(ACCESS_TAGS_ENV) or "")
    names = [part.strip() for part in raw.split(",") if part.strip()]
    try:
        return tuple(validate_tags(names))
    except ContractError as exc:
        raise TiledConfigError(f"{ACCESS_TAGS_ENV}: {exc}") from None


def local_tiled_target(settings: DeploymentSettings, managed: LocalTiled | None) -> str | None:
    """The one target the ``:local`` gate may allow, or ``None`` (nothing is allowed).

    ``None`` unless the profile is exactly ``:local``, a Tiled is configured, and its base URL equals
    ``settings.tiled_target``: the managed server's loopback URL, or, for an external Tiled (the
    ``als-hub-dev`` image), its ``F2W_TILED_URL`` provided a writer secret file is configured.
    """
    if settings.profile is not DeploymentProfile.LOCAL or managed is None or managed.profile != "local":
        return None
    if isinstance(managed, ExternalTiledConfig):
        if managed.writer_secret_file is None:
            return None
        own = managed.url
    else:
        own = f"http://{managed.host}:{managed.port}"
    try:
        own = normalize_tiled_target(own)
    except ValueError:
        return None
    return own if own == settings.tiled_target else None


class _ReadOnlyScanner:
    """The two complete reads of the managed Tiled; the write methods of the client are not reachable from here."""

    def __init__(self, client: TiledMutationClient) -> None:
        self._client = client

    def __repr__(self) -> str:  # never show the client (it holds the credential provider)
        return "ReadOnlyTiledScanner()"

    def scan_entities(self) -> list[JsonObject]:
        """Every entity row of the managed Tiled."""
        return self._client.scan_entities()

    def scan_links(self) -> list[JsonObject]:
        """Every link row of the managed Tiled."""
        return self._client.scan_links()


def local_graph_scanner(settings: DeploymentSettings, managed: LocalTiled | None) -> GraphScanner | None:
    """Read-only scanner of the ``:local`` image's own Tiled for the UI graph sources, or ``None``.

    Same condition as the publication gate (:func:`local_tiled_target`): only the managed loopback Tiled that is
    this deployment's own target, never an ALS or external target, and nothing a request can name. The writer
    credential is read lazily per request from the managed secret file and stays inside the client.
    """
    target = local_tiled_target(settings, managed)
    if target is None or managed is None:
        return None
    return _ReadOnlyScanner(TiledMutationClient(target, profile="local", credential=credential_provider(managed),
                                                **client_options(managed)))


def local_publication_gate(settings: DeploymentSettings, managed: LocalTiled | None) -> PublicationGate:
    """The H5 gate for this deployment: the image's own Tiled on ``:local``, otherwise empty."""
    target = local_tiled_target(settings, managed)
    return PublicationGate(frozenset({target})) if target else PublicationGate()


class LocalRevisionProbe:
    """Schema/vocabulary revisions in force on ``:local``.

    The schema revision is a digest of the import fingerprints of the registered schemas; the vocabulary
    has no separate revision on the image yet, so it is a fixed label (an approval still binds to it).
    """

    def __init__(self, fingerprints: frozenset[str]) -> None:
        self._schema = hashlib.sha256("\n".join(sorted(fingerprints)).encode()).hexdigest()

    def schema_fingerprint(self) -> str:
        """Digest of the supported schema fingerprints."""
        return self._schema

    def vocabulary_revision(self) -> str:
        """Fixed label: no separately versioned vocabulary on ``:local``."""
        return VOCABULARY_REVISION


class LocalIndexBuilder:
    """On ``:local`` the frozen JSON graph is the retrieval source: the "index" is a verified pointer to it."""

    def __init__(self, storage_kg: Path) -> None:
        self.root = Path(storage_kg)

    def build(self, ctx: RequestContext, snapshot: FrozenSnapshot, receipt: object) -> IndexRef:
        """Return the stable reference for the (snapshot, receipt) pair."""
        receipt_id = str(getattr(receipt, "receipt_id", ""))
        return IndexRef(ref=f"local-json:{snapshot.ref}@{snapshot.sha256[:16]}", snapshot_sha256=snapshot.sha256,
                        receipt_id=receipt_id)

    def verify(self, ctx: RequestContext, index: IndexRef) -> bool:
        """Whether the snapshot graph the reference names still has the recorded bytes."""
        ref = index.ref.removeprefix("local-json:").split("@", 1)[0]
        corpus, _, snap = ref.partition("/")
        if not corpus or not SNAPSHOT_ID_RE.match(snap):
            return False
        try:
            data = (self.root / corpus / snap / "graph.json").read_bytes()
        except OSError:
            return False
        return hashlib.sha256(data).hexdigest() == index.snapshot_sha256


@dataclass(frozen=True)
class LocalPublication:
    """What :func:`build_local_publication` wired."""

    publication: Publication
    gate: PublicationGate
    step: ReplacementPublishStep
    target: str
    storage_kg: Path
    #: The lazily resolved UI Save target (T18D), attached to the legacy service by ``create_api_app``.
    save_provider: LocalSaveProvider


def build_local_publication(jobs: JobService, settings: DeploymentSettings, managed: LocalTiled, *,
                            workdir: Path, ops_root: Path, audit: AuditRecorder | None = None,
                            clock: Callable[[], datetime] | None = None,
                            epoch: Callable[[], float] = time.time,
                            registry: SchemaRegistry | None = None,
                            access_tags: Sequence[str] = ()) -> LocalPublication | None:
    """Register the real publication job on ``jobs`` for the image's own Tiled; ``None`` if not applicable.

    Used by the API process (``create_api_app``) and by the worker that runs the jobs
    (``workers.factories.library_service``): both build the same step, stores and gate.

    Args:
        jobs: The job service of this process (its job database is the one the API and worker share).
        settings: Startup deployment settings.
        managed: The managed or external Tiled configuration of the image.
        workdir: Session workdir; frozen snapshots live under ``<workdir>/storage_kg``.
        ops_root: Operations directory (job, audit and curation stores); importer state goes beside it.
        audit: Audit recorder; default one over ``<ops_root>/audit.sqlite3``.
        clock: Timezone-aware time source of the importer.
        epoch: Epoch-seconds source of the publication stores.
        registry: Schema registry (default: discovered).
        access_tags: Tiled access tags written on every record (see :data:`ACCESS_TAGS_ENV`); none by default.
    """
    target = local_tiled_target(settings, managed)
    if target is None:
        return None
    registry = registry or SchemaRegistry.discover()
    fingerprints = tj.default_supported_schema_fingerprints(registry)
    storage_kg = Path(workdir) / SNAPSHOTS_DIRNAME
    storage_kg.mkdir(parents=True, exist_ok=True)
    state_dir = Path(ops_root) / STATE_DIRNAME
    state_dir.mkdir(parents=True, exist_ok=True)
    now = clock or (lambda: datetime.now(UTC))
    # The writer credential: read lazily per request (never cached or logged).
    client = TiledMutationClient(target, profile="local", credential=credential_provider(managed),
                                 **client_options(managed))
    access_blob = {"tags": list(access_tags)} if access_tags else {}

    def journal_for(scope: str) -> ej.EditJournal:
        # The per-corpus Save journal: the import-time conflict block reads the very file Save writes.
        return local_edit_journal(state_dir, target, scope)

    step = ReplacementPublishStep(client=client, settings=settings, supported_schema_fingerprints=fingerprints,
                                  storage_kg=storage_kg, state_dir=state_dir, clock=now, edit_journals=journal_for,
                                  access_blob=access_blob)
    recorder = audit or AuditRecorder(AuditLog(Path(ops_root) / "audit.sqlite3", clock=epoch))
    operator = local_operator_context(settings, request_id="local-publication")
    store = PublishStore(jobs.store.db, clock=epoch)
    deps = PublicationDeps(
        snapshots=DirectorySnapshotSource(storage_kg), step=step, index=LocalIndexBuilder(storage_kg),
        probe=LocalRevisionProbe(fingerprints), store=store, audit=recorder,
        ctx_for=lambda job: worker_context(operator, run_id=job.job_id), clock=epoch,
        verify_approval=lambda approval, plan, at: verify_approval(approval, plan, settings, at=at),
        auto_approve=noop_rollback_auto_approver(settings, clock=now))
    save_provider = LocalSaveProvider(settings=settings, managed=managed, target=target, storage_kg=storage_kg,
                                      state_dir=state_dir, store=store, clock=now, namespace=step.namespace,
                                      access_blob=step.access_blob)
    return LocalPublication(Publication(jobs, deps), PublicationGate(frozenset({target})), step, target, storage_kg,
                            save_provider)


def managed_tiled_from(environ: Mapping[str, str]) -> LocalTiled | None:
    """The Tiled configuration of the startup environment (managed, or external on ``als-hub-dev``), or ``None``.

    A configuration error is logged, never raised.
    """
    try:
        settings = load_tiled_settings(environ)
        return settings.managed or settings.external
    except TiledConfigError as exc:
        logger.warning("local publication not wired: %s", exc)
        return None


def install_local_publication(operations: F2WOperations, *, environ: Mapping[str, str], workdir: Path,
                              ops_root: Path, clock: Callable[[], datetime] | None = None,
                              registry: SchemaRegistry | None = None) -> LocalPublication | None:
    """Wire publication and the H5 gate of ``operations`` for the ``:local`` image's own Tiled.

    A no-op (returns ``None``, the gate stays as it was) on every other profile, when the operations
    already carry a publication, or when no managed Tiled matching the settings is configured.
    """
    settings = operations.settings
    if settings.profile is not DeploymentProfile.LOCAL or operations.publication is not None:
        return None
    managed = managed_tiled_from(environ)
    if managed is None:
        return None
    try:
        tags = access_tags_from(environ)
    except TiledConfigError as exc:
        logger.warning("local publication not wired: %s", exc)
        return None
    wired = build_local_publication(operations.jobs, settings, managed, workdir=workdir, ops_root=ops_root,
                                    audit=operations.audit, clock=clock, registry=registry, access_tags=tags)
    if wired is None:
        logger.warning("local publication not wired: the managed Tiled is not this deployment's Tiled target")
        return None
    operations.publication = wired.publication
    operations.gate = wired.gate
    if operations.merge_apply is None and operations.curation is not None:
        # T07B: the apply adapter over the same lazily resolved Save port (journaled node patches on the active
        # publication). No governed vocabulary is approved on the image before H5, so ``vocabulary`` is ``None``
        # and the route answers the typed ``unsupported_capability`` until the owner wires one.
        from ..modules.canonicalization.apply_adapters import MergeApplyService

        operations.merge_apply = MergeApplyService(
            cases=operations.curation, vocabulary=None, port=wired.save_provider.backend, target=wired.target,
            clock=clock or (lambda: datetime.now(UTC)))
    return wired


def post_extraction_publisher(operations: F2WOperations, wired: LocalPublication,
                              *, registry: SchemaRegistry | None = None) -> PostExtractionPublisher | None:
    """The post-extraction publisher for the one corpus the deployment is scoped to, or ``None``.

    The corpus comes from the trusted startup setting ``F2W_CORPUS_SCOPE`` and must name exactly one
    corpus; otherwise the legacy phases keep reporting ``skipped`` (JSON available, Tiled unavailable).
    """
    scope = sorted(operations.settings.corpus_scope)
    if len(scope) != 1:
        return None
    return PostExtractionPublisher(
        operations, freeze=snapshot_freezer(storage_kg=wired.storage_kg, corpus=scope[0], registry=registry),
        is_safe=wired.step.plan_is_safe, target=wired.target)


__all__ = ("ACCESS_TAGS_ENV", "LocalIndexBuilder", "LocalPublication", "LocalRevisionProbe", "SNAPSHOTS_DIRNAME", "STATE_DIRNAME",
           "access_tags_from", "build_local_publication", "install_local_publication", "local_graph_scanner", "local_publication_gate",
           "local_tiled_target", "managed_tiled_from", "post_extraction_publisher")
