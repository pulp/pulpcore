from functools import partial
from itertools import islice
from logging import getLogger

from django.db import transaction
from django.db.models import F, Func
from django.db.models.deletion import ProtectedError

from pulpcore.app.models import (
    Artifact,
    Content,
    ContentArtifact,
    ProgressReport,
    PublishedMetadata,
    Repository,
    RepositoryVersion,
)
from pulpcore.app.util import get_domain

log = getLogger(__name__)


def _unlink_files(files, storage):
    for name in files:
        storage.delete(name)


def _delete_artifacts_individually(artifact_pks):
    deleted = 0
    for artifact in Artifact.objects.filter(pk__in=artifact_pks):
        try:
            artifact.delete()
        except ProtectedError as error:
            log.debug(error)
        else:
            deleted += 1
    return deleted


def reclaim_space(repo_pks, keeplist_rv_pks=None, force=False, **kwargs):
    """
    This task frees-up disk space by removing Artifact files from the filesystem for Content
    exclusive to the list of provided repos.

    Note: content marked as `proctected` will be excluded from the reclaim disk space.

    Kwargs:
        repo_pks (list): A list of repo pks the disk reclaim space is performed on.
        keeplist_rv_pks (list): A list of repo version pks that will be excluded from the reclaim
        disk space.
        force (bool): If True, uploaded content will be taken into account.

    """
    reclaimed_repos = Repository.objects.filter(pk__in=repo_pks)
    for repo in reclaimed_repos:
        repo.invalidate_cache(everything=True)

    domain = get_domain()
    rest_of_repos = Repository.objects.filter(pulp_domain=domain).exclude(pk__in=repo_pks)
    c_reclaim_qs = Content.objects.filter(repositories__in=repo_pks)
    if rest_of_repos.exists():
        c_keep_qs = Content.objects.filter(repositories__in=rest_of_repos)
        c_reclaim_qs = c_reclaim_qs.exclude(pk__in=c_keep_qs)
    c_reclaim_qs = c_reclaim_qs.exclude(pulp_type=PublishedMetadata.get_pulp_type())

    if keeplist_rv_pks:
        rv_content = (
            RepositoryVersion.objects.filter(pk__in=keeplist_rv_pks)
            .annotate(content_pk=Func(F("content_ids"), function="unnest"))
            .values("content_pk")
        )
        c_reclaim_qs = c_reclaim_qs.exclude(pk__in=rv_content)

    content_types = c_reclaim_qs.order_by().values_list("pulp_type", flat=True).distinct()
    unprotected = [
        pulp_type
        for pulp_type in content_types
        if not Content.get_model_for_pulp_type(pulp_type).PROTECTED_FROM_RECLAIM
    ]

    # Keep matching content IDs in the database to avoid loading them into worker memory.
    ca_qs = ContentArtifact.objects.filter(
        content__in=c_reclaim_qs.values("pk"),
        content__pulp_type__in=unprotected,
        artifact__isnull=False,
    )
    if not force:
        ca_qs = ca_qs.filter(remoteartifact__isnull=False)
    # Count distinct artifacts in SQL without loading all artifact IDs into worker memory.
    artifact_pks = ca_qs.order_by().values_list("artifact_id", flat=True).distinct()
    batch_size = 1000

    with ProgressReport(
        message="Reclaim disk space",
        total=artifact_pks.count(),
        code="reclaim-space.artifact",
    ) as progress_bar:
        # Process artifacts in batches
        stream = ca_qs.values_list("pk", "artifact_id").iterator(chunk_size=batch_size)
        while batch := list(islice(stream, batch_size)):
            # Clear every eligible link to each artifact before attempting deletion.
            ContentArtifact.objects.filter(pk__in=[ca_pk for ca_pk, _ in batch]).update(
                artifact=None
            )
            batch_artifact_pks = {artifact_pk for _, artifact_pk in batch}
            # Artifacts still referenced by an ineligible association must survive, as the
            # per-object PROTECT check would have skipped them.
            safe = Artifact.objects.filter(
                pk__in=batch_artifact_pks, content_memberships__isnull=True
            )
            files = list(safe.values_list("file", flat=True))
            storage = get_domain().get_storage()
            try:
                deleted, _ = safe.delete()
            except ProtectedError:
                # A concurrent task linked one of these artifacts after the reference query.
                deleted = _delete_artifacts_individually(batch_artifact_pks)
            else:
                transaction.on_commit(partial(_unlink_files, files, storage))
            progress_bar.increase_by(deleted)
