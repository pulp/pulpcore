from logging import getLogger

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

    progress_bar = ProgressReport(
        message="Reclaim disk space",
        total=artifact_pks.count(),
        code="reclaim-space.artifact",
        done=0,
        state="running",
    )
    progress_bar.save()

    counter = 0
    interval = 100
    # Keep artifact ID memory bounded by fetching ordered batches and resuming after
    # the last ID without retaining previously processed IDs.
    last_pk = None
    while True:
        batch = artifact_pks
        if last_pk is not None:
            batch = batch.filter(artifact_id__gt=last_pk)
        batch = list(batch.order_by("artifact_id")[:batch_size])
        if not batch:
            break
        last_pk = batch[-1]
        # Clear every eligible link to each artifact before attempting deletion.
        ca_qs.filter(artifact_id__in=batch).update(artifact=None)
        artifacts_to_delete = Artifact.objects.filter(pk__in=batch)

        for artifact in artifacts_to_delete.iterator():
            try:
                # we need to manually call delete() because it cleans up the file on the filesystem
                artifact.delete()
            except ProtectedError as e:
                # Rarely artifact could be shared between two different content units.
                # Just log and skip the artifact deletion in this case
                log.debug(e)
            else:
                progress_bar.done += 1
                counter += 1

            if counter >= interval:
                progress_bar.save()
                counter = 0

    progress_bar.state = "completed"
    progress_bar.save()
