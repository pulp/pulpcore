from hashlib import sha256
from importlib import import_module
from uuid import uuid4

from pulpcore.app.models import Artifact, Content, ContentArtifact, Repository, RepositoryContent
from pulpcore.app.models.storage import get_artifact_path


def test_reclaim_artifacts_across_batches(db, monkeypatch):
    reclaim = import_module("pulpcore.app.tasks.reclaim_space")
    # The base Content type is protected by default.
    monkeypatch.setattr(Content, "PROTECTED_FROM_RECLAIM", False)

    # Capture progress without dispatching a task.
    reports = []

    class Report:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)
            reports.append(self)

        def save(self):
            pass

    monkeypatch.setattr(reclaim, "ProgressReport", Report)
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
