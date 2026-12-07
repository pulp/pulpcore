from hashlib import sha256
from importlib import import_module
from itertools import islice as real_islice
from uuid import uuid4

from django.db.models import QuerySet
from django.db.models.deletion import ProtectedError

from pulpcore.app.models import Artifact, Content, ContentArtifact, Repository, RepositoryContent
from pulpcore.app.models.storage import get_artifact_path


def _capture_progress(monkeypatch, reclaim):
    reports = []

    class Report:
        done = 0

        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)
            reports.append(self)

        def save(self):
            pass

        def __enter__(self):
            self.state = "running"
            return self

        def __exit__(self, exc_type, exc, tb):
            self.state = "completed" if exc_type is None else "failed"

        def increase_by(self, count):
            self.done += count

    monkeypatch.setattr(reclaim, "ProgressReport", Report)
    return reports


def test_reclaim_artifacts_across_batches(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    # Capture progress without dispatching a task.
    reports = _capture_progress(monkeypatch, reclaim)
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

    # Capture progress without dispatching a task.
    reports = _capture_progress(monkeypatch, reclaim)

    # One association per batch forces the two eligible references into different batches.
    def one_at_a_time(iterable, size):
        return real_islice(iterable, 1)

    monkeypatch.setattr(reclaim, "islice", one_at_a_time)

    repository = Repository.objects.create(name=str(uuid4()))
    version = repository.latest_version()
    contents = Content.objects.bulk_create([Content() for _ in range(3)])
    digest_seed = uuid4()
    digests = [sha256(f"{digest_seed}:{i}".encode()).hexdigest() for i in range(2)]
    shared, solo = Artifact.objects.bulk_create(
        [Artifact(file=get_artifact_path(digest), size=0, sha256=digest) for digest in digests]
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

    # The synthetic content has no remote artifacts.
    reclaim.reclaim_space([repository.pk], force=True)

    assert not ContentArtifact.objects.filter(content__in=contents, artifact__isnull=False).exists()
    assert not Artifact.objects.filter(pk__in=[shared.pk, solo.pk]).exists()
    assert (reports[0].total, reports[0].done, reports[0].state) == (2, 2, "completed")


def test_reclaim_batch_delete_falls_back_on_concurrent_reference(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    # Capture progress without dispatching a task.
    reports = _capture_progress(monkeypatch, reclaim)

    # Make the first batch delete look like it raced with a concurrent association.
    original_delete = QuerySet.delete
    raced = False

    def delete_with_race(self, *args, **kwargs):
        nonlocal raced
        if self.model is Artifact and not raced:
            raced = True
            raise ProtectedError("concurrent reference", [])
        return original_delete(self, *args, **kwargs)

    monkeypatch.setattr(QuerySet, "delete", delete_with_race)

    repository = Repository.objects.create(name=str(uuid4()))
    version = repository.latest_version()
    contents = Content.objects.bulk_create([Content() for _ in range(2)])
    digest_seed = uuid4()
    digests = [sha256(f"{digest_seed}:{i}".encode()).hexdigest() for i in range(2)]
    artifacts = Artifact.objects.bulk_create(
        [Artifact(file=get_artifact_path(digest), size=0, sha256=digest) for digest in digests]
    )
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

    # The synthetic content has no remote artifacts.
    reclaim.reclaim_space([repository.pk], force=True)

    assert not ContentArtifact.objects.filter(content__in=contents, artifact__isnull=False).exists()
    assert not Artifact.objects.filter(pk__in=[artifact.pk for artifact in artifacts]).exists()
    assert (reports[0].total, reports[0].done, reports[0].state) == (2, 2, "completed")
