import shutil

import pytest

from pulpcore.app.contexts import with_domain
from pulpcore.app.models import Artifact, Domain, ProfileArtifact, Task
from pulpcore.app.models.domain import storages
from pulpcore.app.util import get_domain
from pulpcore.constants import TASK_STATES
from pulpcore.tasking import _util


@pytest.fixture
def profile_domain_factory(db, tmp_path):
    domains = []

    def create_domain(name):
        domain = Domain.objects.create(
            name=name,
            storage_class="pulpcore.app.models.storage.FileSystem",
            storage_settings={"location": str(tmp_path / f"storage-{name}")},
        )
        domains.append(domain)
        return domain

    yield create_domain

    for domain in reversed(domains):
        domain_pk = domain.pk
        storage_path = tmp_path / f"storage-{domain.name}"
        try:
            with with_domain(domain):
                domain.delete()
        finally:
            storages.pop(domain_pk, None)
            # Artifact file deletion is deferred until commit, but the test transaction rolls back.
            if storage_path.exists():
                shutil.rmtree(storage_path)


@pytest.mark.django_db
def test_profile_artifact_deduplication_is_domain_scoped(tmp_path, profile_domain_factory):
    domains = [profile_domain_factory(f"profile-{index}") for index in range(2)]
    tasks = [
        Task.objects.create(name="test", state=TASK_STATES.COMPLETED, logging_cid="", pulp_domain=d)
        for d in (domains[0], domains[1], domains[1])
    ]
    with with_domain(domains[0]):
        for index, task in enumerate(tasks):
            path = tmp_path / f"profile-{index}"
            path.write_bytes(b"identical diagnostic data")
            _util._save_profile_artifact(task, str(path), "memory_profile")
            assert get_domain() == domains[0]

    artifacts = [ProfileArtifact.objects.get(task=task).artifact for task in tasks]
    assert [artifact.pulp_domain_id for artifact in artifacts] == [
        domains[0].pk,
        domains[1].pk,
        domains[1].pk,
    ]
    assert artifacts[0].pk != artifacts[1].pk == artifacts[2].pk
    assert Artifact.objects.filter(sha256=artifacts[0].sha256).count() == 2
