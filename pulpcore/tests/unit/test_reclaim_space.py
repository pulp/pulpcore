from hashlib import sha256
from importlib import import_module
from logging import WARNING
from uuid import uuid4

from django.core.files.base import ContentFile
from django.db import IntegrityError
from django.db.models import QuerySet

from pulpcore.app.models import (
    Artifact,
    Content,
    ContentArtifact,
    ProfileArtifact,
    Remote,
    RemoteArtifact,
    Repository,
    RepositoryContent,
    Task,
)
from pulpcore.app.models.storage import get_artifact_path
from pulpcore.app.util import get_domain
from pulpcore.constants import TASK_STATES


def _capture_progress(monkeypatch, reclaim):
    reports = []

    class Report:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)
            reports.append(self)

        def save(self):
            pass

        def increase_by(self, count):
            self.done += count

    monkeypatch.setattr(reclaim, "ProgressReport", Report)
    return reports


def _artifacts_with_files(digests, payload=b"payload"):
    storage = get_domain().get_storage()
    names = [get_artifact_path(digest) for digest in digests]
    for name in names:
        storage.save(name, ContentFile(payload))
    artifacts = Artifact.objects.bulk_create(
        [
            Artifact(file=name, size=len(payload), sha256=digest)
            for name, digest in zip(names, digests)
        ]
    )
    return artifacts, storage, names


def _digests(count, seed=None):
    seed = seed or uuid4()
    return [sha256(f"{seed}:{i}".encode()).hexdigest() for i in range(count)]


def test_reclaim_artifacts_across_batches(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    # Capture progress without dispatching a task.
    reports = _capture_progress(monkeypatch, reclaim)
    monkeypatch.setattr(reclaim, "BATCH_SIZE", 1000)
    repository = Repository.objects.create(name=str(uuid4()))
    version = repository.latest_version()
    # 1,001 artifacts cross the batch boundary; one more is unrelated to the repository.
    contents = Content.objects.bulk_create([Content() for _ in range(1001)])
    digest_seed = uuid4()
    digests = [sha256(f"{digest_seed}:{i}".encode()).hexdigest() for i in range(1002)]
    all_artifacts = Artifact.objects.bulk_create(
        [Artifact(file=get_artifact_path(digest), size=0, sha256=digest) for digest in digests]
    )
    artifacts, unrelated_artifact = all_artifacts[:-1], all_artifacts[-1]
    RepositoryContent.objects.bulk_create(
        [
            RepositoryContent(repository=repository, version_added=version, content=content)
            for content in contents
        ]
    )
    ContentArtifact.objects.bulk_create(
        [
            ContentArtifact(content=content, artifact=artifact, relative_path=str(i))
            for i, (content, artifact) in enumerate(zip(contents, artifacts))
        ]
    )
    # Two eligible paths share one artifact, which is also referenced by unrelated content.
    ContentArtifact.objects.create(
        content=contents[0], artifact=artifacts[0], relative_path="alias"
    )
    other_content = Content.objects.create()
    protected = ContentArtifact.objects.create(
        content=other_content, artifact=artifacts[0], relative_path="protected"
    )

    # The synthetic content has no remote artifacts.
    reclaim.reclaim_space([repository.pk], force=True)

    # Eligible links are cleared, but the shared and unrelated artifacts remain.
    assert not ContentArtifact.objects.filter(content__in=contents, artifact__isnull=False).exists()
    assert list(
        Artifact.objects.filter(pk__in=[artifact.pk for artifact in artifacts]).values_list(
            "pk", flat=True
        )
    ) == [artifacts[0].pk]
    assert Artifact.objects.filter(pk=unrelated_artifact.pk).exists()
    protected.refresh_from_db()
    assert protected.artifact_id == artifacts[0].pk
    # The protected artifact is counted as a candidate but not as a completed deletion.
    assert (reports[0].total, reports[0].done, reports[0].state) == (1001, 1000, "completed")


def test_reclaim_shared_artifact_across_batches(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    reports = _capture_progress(monkeypatch, reclaim)
    monkeypatch.setattr(reclaim, "BATCH_SIZE", 1)

    repository = Repository.objects.create(name=str(uuid4()))
    version = repository.latest_version()
    contents = Content.objects.bulk_create([Content() for _ in range(3)])
    shared, solo = Artifact.objects.bulk_create(
        [Artifact(file=get_artifact_path(digest), size=0, sha256=digest) for digest in _digests(2)]
    )
    RepositoryContent.objects.bulk_create(
        [
            RepositoryContent(repository=repository, version_added=version, content=content)
            for content in contents
        ]
    )
    ContentArtifact.objects.bulk_create(
        [
            ContentArtifact(content=contents[0], artifact=shared, relative_path="shared-0"),
            ContentArtifact(content=contents[1], artifact=shared, relative_path="shared-1"),
            ContentArtifact(content=contents[2], artifact=solo, relative_path="solo"),
        ]
    )

    reclaim.reclaim_space([repository.pk], force=True)

    assert not ContentArtifact.objects.filter(content__in=contents, artifact__isnull=False).exists()
    assert not Artifact.objects.filter(pk__in=[shared.pk, solo.pk]).exists()
    assert (reports[0].total, reports[0].done, reports[0].state) == (2, 2, "completed")


def test_reclaim_keeps_file_of_artifact_shared_with_kept_repository(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    reports = _capture_progress(monkeypatch, reclaim)
    repository = Repository.objects.create(name=str(uuid4()))
    kept_repository = Repository.objects.create(name=str(uuid4()))
    reclaimed_content = Content.objects.create()
    kept_content = Content.objects.create()
    artifacts, storage, names = _artifacts_with_files(_digests(1))
    artifact = artifacts[0]
    RepositoryContent.objects.bulk_create(
        [
            RepositoryContent(
                repository=repository,
                version_added=repository.latest_version(),
                content=reclaimed_content,
            ),
            RepositoryContent(
                repository=kept_repository,
                version_added=kept_repository.latest_version(),
                content=kept_content,
            ),
        ]
    )
    reclaimed_link = ContentArtifact.objects.create(
        content=reclaimed_content, artifact=artifact, relative_path="reclaimed"
    )
    kept_link = ContentArtifact.objects.create(
        content=kept_content, artifact=artifact, relative_path="kept"
    )

    reclaim.reclaim_space([repository.pk], force=True)

    reclaimed_link.refresh_from_db()
    kept_link.refresh_from_db()
    assert reclaimed_link.artifact is None
    assert kept_link.artifact_id == artifact.pk
    assert Artifact.objects.filter(pk=artifact.pk).exists()
    assert storage.exists(names[0])
    assert (reports[0].total, reports[0].done, reports[0].state) == (1, 0, "completed")


def test_reclaim_survives_membership_added_before_delete(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    reports = _capture_progress(monkeypatch, reclaim)
    repository = Repository.objects.create(name=str(uuid4()))
    content = Content.objects.create()
    late_content = Content.objects.create()
    artifacts, storage, names = _artifacts_with_files(_digests(1))
    artifact = artifacts[0]
    RepositoryContent.objects.create(
        repository=repository, version_added=repository.latest_version(), content=content
    )
    ContentArtifact.objects.create(content=content, artifact=artifact, relative_path="reclaimed")

    # Simulate a task linking the artifact after the candidate snapshot.
    original_delete = QuerySet.delete
    added = False

    def delete_with_late_membership(self, *args, **kwargs):
        nonlocal added
        if self.model is Artifact and not added:
            added = True
            ContentArtifact.objects.create(
                content=late_content, artifact=artifact, relative_path="late"
            )
        return original_delete(self, *args, **kwargs)

    monkeypatch.setattr(QuerySet, "delete", delete_with_late_membership)

    reclaim.reclaim_space([repository.pk], force=True)

    assert added
    assert Artifact.objects.filter(pk=artifact.pk).exists()
    assert storage.exists(names[0])
    assert (reports[0].total, reports[0].done, reports[0].state) == (1, 0, "completed")


def test_reclaim_batch_delete_falls_back_on_concurrent_reference(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    reports = _capture_progress(monkeypatch, reclaim)

    # Make the first batch delete look like it raced with a concurrent association.
    original_delete = QuerySet.delete
    raced = False

    def delete_with_race(self, *args, **kwargs):
        nonlocal raced
        if self.model is Artifact and not raced:
            raced = True
            raise IntegrityError("concurrent reference")
        return original_delete(self, *args, **kwargs)

    monkeypatch.setattr(QuerySet, "delete", delete_with_race)

    repository = Repository.objects.create(name=str(uuid4()))
    contents = Content.objects.bulk_create([Content() for _ in range(2)])
    artifacts = Artifact.objects.bulk_create(
        [Artifact(file=get_artifact_path(digest), size=0, sha256=digest) for digest in _digests(2)]
    )
    RepositoryContent.objects.bulk_create(
        [
            RepositoryContent(
                repository=repository,
                version_added=repository.latest_version(),
                content=content,
            )
            for content in contents
        ]
    )
    ContentArtifact.objects.bulk_create(
        [
            ContentArtifact(content=content, artifact=artifact, relative_path=str(i))
            for i, (content, artifact) in enumerate(zip(contents, artifacts))
        ]
    )

    reclaim.reclaim_space([repository.pk], force=True)

    assert not ContentArtifact.objects.filter(content__in=contents, artifact__isnull=False).exists()
    assert not Artifact.objects.filter(pk__in=[artifact.pk for artifact in artifacts]).exists()
    assert (reports[0].total, reports[0].done, reports[0].state) == (2, 2, "completed")


def test_unlink_files_continues_after_failure(caplog):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")

    class Storage:
        def __init__(self):
            self.deleted = []

        def delete(self, name):
            if name == "bad":
                raise OSError("storage unavailable")
            self.deleted.append(name)

    storage = Storage()
    with caplog.at_level(WARNING, logger=reclaim.log.name):
        reclaim._unlink_files(["bad", "good"], storage)

    assert storage.deleted == ["good"]
    assert "bad" in caplog.text


def test_reclaim_progress_ignores_cascaded_deletes(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    reports = _capture_progress(monkeypatch, reclaim)
    repository = Repository.objects.create(name=str(uuid4()))
    content = Content.objects.create()
    artifacts = Artifact.objects.bulk_create(
        [Artifact(file=get_artifact_path(digest), size=0, sha256=digest) for digest in _digests(1)]
    )
    artifact = artifacts[0]
    RepositoryContent.objects.create(
        repository=repository, version_added=repository.latest_version(), content=content
    )
    ContentArtifact.objects.create(content=content, artifact=artifact, relative_path="reclaimed")
    task = Task.objects.create(name="test", state=TASK_STATES.COMPLETED, logging_cid="")
    profile = ProfileArtifact.objects.create(artifact=artifact, task=task, name="profile")

    reclaim.reclaim_space([repository.pk], force=True)

    assert not Artifact.objects.filter(pk=artifact.pk).exists()
    assert not ProfileArtifact.objects.filter(pk=profile.pk).exists()
    assert (reports[0].total, reports[0].done, reports[0].state) == (1, 1, "completed")


def test_reclaim_does_not_duplicate_remote_associations(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    reports = _capture_progress(monkeypatch, reclaim)
    repository = Repository.objects.create(name=str(uuid4()))
    content = Content.objects.create()
    artifacts = Artifact.objects.bulk_create(
        [Artifact(file=get_artifact_path(digest), size=0, sha256=digest) for digest in _digests(1)]
    )
    artifact = artifacts[0]
    RepositoryContent.objects.create(
        repository=repository, version_added=repository.latest_version(), content=content
    )
    link = ContentArtifact.objects.create(
        content=content, artifact=artifact, relative_path="reclaimed"
    )
    remotes = [
        Remote.objects.create(name=str(uuid4()), url=f"https://{i}.example.test") for i in range(2)
    ]
    RemoteArtifact.objects.bulk_create(
        [RemoteArtifact(content_artifact=link, remote=remote, url=remote.url) for remote in remotes]
    )

    reclaim.reclaim_space([repository.pk])

    assert not Artifact.objects.filter(pk=artifact.pk).exists()
    assert (reports[0].total, reports[0].done, reports[0].state) == (1, 1, "completed")
