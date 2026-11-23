"""Tests for repositories without repository versions."""

import hashlib
import uuid

import pytest
from aiohttp import ClientResponseError

from pulpcore.client.pulp_file import ApiException


@pytest.fixture
def unversioned_repo(file_repository_factory):
    return file_repository_factory(versioned=False)


@pytest.fixture
def download(http_get, distribution_base_url):
    def _download(distribution, path):
        return http_get(f"{distribution_base_url(distribution.base_url)}{path}")

    return _download


def _modify(file_bindings, monitor_task, repo, add=(), remove=()):
    body = {
        "add_content_units": [c.pulp_href for c in add],
        "remove_content_units": [c.pulp_href for c in remove],
    }
    return monitor_task(file_bindings.RepositoriesFileApi.modify(repo.pulp_href, body).task)


@pytest.mark.parallel
def test_create_unversioned_repository(file_bindings, unversioned_repo):
    """Verify that an unversioned repository has no versions and no `latest_version_href`."""
    assert unversioned_repo.versioned is False
    assert unversioned_repo.latest_version_href is None
    versions = file_bindings.RepositoriesFileVersionsApi.list(unversioned_repo.pulp_href)
    assert versions.count == 0


@pytest.mark.parallel
def test_add_serve_and_remove_content(
    file_bindings,
    unversioned_repo,
    file_distribution_factory,
    file_content_unit_with_name_factory,
    monitor_task,
    download,
):
    """
    Verify that added content is served and listed, also by the distribution `with_content`
    filter, right away and no longer once removed, and that no version is created.
    """
    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    path = str(uuid.uuid4())
    content = file_content_unit_with_name_factory(path)

    task = _modify(file_bindings, monitor_task, unversioned_repo, add=[content])
    assert task.created_resources == []
    versions = file_bindings.RepositoriesFileVersionsApi.list(unversioned_repo.pulp_href)
    assert versions.count == 0
    assert hashlib.sha256(download(distribution, path)).hexdigest() == content.sha256
    listed = file_bindings.ContentFilesApi.list(repository_version=unversioned_repo.pulp_href)
    assert [c.pulp_href for c in listed.results] == [content.pulp_href]
    distributions = file_bindings.DistributionsFileApi.list(with_content=content.pulp_href)
    assert [d.pulp_href for d in distributions.results] == [distribution.pulp_href]

    _modify(file_bindings, monitor_task, unversioned_repo, remove=[content])
    with pytest.raises(ClientResponseError) as exc:
        download(distribution, path)
    assert exc.value.status == 404
    listed = file_bindings.ContentFilesApi.list(repository_version=unversioned_repo.pulp_href)
    assert listed.count == 0
    distributions = file_bindings.DistributionsFileApi.list(with_content=content.pulp_href)
    assert distributions.count == 0


@pytest.mark.parallel
def test_same_relative_path_replaces_content(
    file_bindings,
    unversioned_repo,
    file_distribution_factory,
    file_content_unit_with_name_factory,
    monitor_task,
    download,
):
    """Verify that adding content with the same relative path replaces the existing content."""
    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    path = str(uuid.uuid4())
    first = file_content_unit_with_name_factory(path)
    second = file_content_unit_with_name_factory(path)

    _modify(file_bindings, monitor_task, unversioned_repo, add=[first])
    _modify(file_bindings, monitor_task, unversioned_repo, add=[second])

    assert hashlib.sha256(download(distribution, path)).hexdigest() == second.sha256


@pytest.mark.parallel
def test_upload_into_repository(
    file_bindings,
    unversioned_repo,
    file_distribution_factory,
    monitor_task,
    download,
    tmp_path,
):
    """Verify that content uploaded with `repository` is served right away, without a version."""
    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    path = str(uuid.uuid4())
    data = uuid.uuid4().bytes
    file_path = tmp_path / path
    file_path.write_bytes(data)

    task = monitor_task(
        file_bindings.ContentFilesApi.create(
            file=str(file_path), relative_path=path, repository=unversioned_repo.pulp_href
        ).task
    )

    versions = file_bindings.RepositoriesFileVersionsApi.list(unversioned_repo.pulp_href)
    assert versions.count == 0
    assert download(distribution, path) == data
    listed = file_bindings.ContentFilesApi.list(repository_version=unversioned_repo.pulp_href)
    assert [c.pulp_href for c in listed.results] == task.created_resources


@pytest.mark.parallel
def test_unversioned_restrictions(
    file_bindings,
    pulpcore_bindings,
    file_repository_factory,
    file_remote_factory,
    file_distribution_factory,
    basic_manifest_path,
    unversioned_repo,
    tmp_path,
):
    """
    Verify that unversioned repositories reject `autopublish`, `retain_checkpoints`,
    `retain_repo_versions`, a change of `versioned`, checkpoint publications, checkpoint
    distributions, sync and export.
    """
    with pytest.raises(ApiException) as exc:
        file_repository_factory(versioned=False, autopublish=True)
    assert exc.value.status == 400

    with pytest.raises(ApiException) as exc:
        file_repository_factory(versioned=False, retain_checkpoints=1)
    assert exc.value.status == 400

    with pytest.raises(ApiException) as exc:
        file_repository_factory(versioned=False, retain_repo_versions=1)
    assert exc.value.status == 400

    with pytest.raises(ApiException) as exc:
        file_bindings.RepositoriesFileApi.partial_update(
            unversioned_repo.pulp_href, {"retain_checkpoints": 1}
        )
    assert exc.value.status == 400

    with pytest.raises(ApiException) as exc:
        file_bindings.RepositoriesFileApi.partial_update(
            unversioned_repo.pulp_href, {"versioned": True}
        )
    assert exc.value.status == 400

    with pytest.raises(ApiException) as exc:
        file_bindings.PublicationsFileApi.create(
            {"repository": unversioned_repo.pulp_href, "checkpoint": True}
        )
    assert exc.value.status == 400

    with pytest.raises(ApiException) as exc:
        file_distribution_factory(repository=unversioned_repo.pulp_href, checkpoint=True)
    assert exc.value.status == 400

    remote = file_remote_factory(manifest_path=basic_manifest_path)
    with pytest.raises(ApiException) as exc:
        file_bindings.RepositoriesFileApi.sync(
            unversioned_repo.pulp_href, {"remote": remote.pulp_href}
        )
    assert exc.value.status == 400

    with pytest.raises(pulpcore_bindings.module.ApiException) as exc:
        pulpcore_bindings.ExportersPulpApi.create(
            {
                "name": str(uuid.uuid4()),
                "repositories": [unversioned_repo.pulp_href],
                "path": str(tmp_path),
            }
        )
    assert exc.value.status == 400


### Publications ###


@pytest.mark.parallel
def test_publication_serves_published_content(
    file_bindings,
    unversioned_repo,
    file_distribution_factory,
    file_content_unit_with_name_factory,
    monitor_task,
    download,
):
    """
    Verify that a publication of an unversioned repository lists and serves the content as it was
    when published, until the repository is published again.
    """
    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    first_path, second_path = str(uuid.uuid4()), str(uuid.uuid4())
    first = file_content_unit_with_name_factory(first_path)
    second = file_content_unit_with_name_factory(second_path)

    def publish():
        body = {"repository": unversioned_repo.pulp_href}
        monitor_task(file_bindings.PublicationsFileApi.create(body).task)

    def manifest():
        return download(distribution, "PULP_MANIFEST").decode()

    _modify(file_bindings, monitor_task, unversioned_repo, add=[first])
    publish()
    publications = file_bindings.PublicationsFileApi.list(repository=unversioned_repo.pulp_href)
    assert publications.count == 1
    assert first_path in manifest()

    # Content added after publishing is neither listed nor served
    _modify(file_bindings, monitor_task, unversioned_repo, add=[second])
    assert second_path not in manifest()
    with pytest.raises(ClientResponseError) as exc:
        download(distribution, second_path)
    assert exc.value.status == 404

    publish()
    assert second_path in manifest()
    assert hashlib.sha256(download(distribution, second_path)).hexdigest() == second.sha256

    # Content removed after publishing is still listed and served
    _modify(file_bindings, monitor_task, unversioned_repo, remove=[first])
    assert first_path in manifest()
    assert hashlib.sha256(download(distribution, first_path)).hexdigest() == first.sha256


@pytest.mark.parallel
def test_publication_patches_previous_manifest(
    file_bindings,
    unversioned_repo,
    file_repository_factory,
    file_distribution_factory,
    file_content_unit_with_name_factory,
    monitor_task,
    download,
):
    """
    Verify that a manifest patched from the previous publication equals one built from all
    content.
    """
    kept, removed, added = (
        file_content_unit_with_name_factory(str(uuid.uuid4())) for _ in range(3)
    )

    def publish(repo):
        distribution = file_distribution_factory(repository=repo.pulp_href)
        body = {"repository": repo.pulp_href}
        monitor_task(file_bindings.PublicationsFileApi.create(body).task)
        # The patch appends added entries, so the order differs from a full build
        return set(download(distribution, "PULP_MANIFEST").decode().splitlines())

    _modify(file_bindings, monitor_task, unversioned_repo, add=[kept, removed])
    publish(unversioned_repo)
    _modify(file_bindings, monitor_task, unversioned_repo, add=[added], remove=[removed])
    patched = publish(unversioned_repo)

    # Without a previous publication, the manifest is built from all content
    other_repo = file_repository_factory(versioned=False)
    _modify(file_bindings, monitor_task, other_repo, add=[kept, added])
    full = publish(other_repo)

    assert len(full) == 2
    assert patched == full
