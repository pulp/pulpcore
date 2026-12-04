"""Tests for repositories without repository versions."""

import hashlib
import os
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
    Verify that added content is served right away and no longer served once removed, and that
    no version is created.
    """
    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    path = str(uuid.uuid4())
    content = file_content_unit_with_name_factory(path)

    task = _modify(file_bindings, monitor_task, unversioned_repo, add=[content])
    assert task.created_resources == []
    versions = file_bindings.RepositoriesFileVersionsApi.list(unversioned_repo.pulp_href)
    assert versions.count == 0
    assert hashlib.sha256(download(distribution, path)).hexdigest() == content.sha256

    _modify(file_bindings, monitor_task, unversioned_repo, remove=[content])
    with pytest.raises(ClientResponseError) as exc:
        download(distribution, path)
    assert exc.value.status == 404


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
def test_unversioned_restrictions(file_bindings, file_repository_factory, unversioned_repo):
    """
    Verify that unversioned repositories reject `autopublish`, `retain_checkpoints`,
    `retain_repo_versions`, a change of `versioned` and checkpoint publications.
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


### Uploads ###


@pytest.mark.parallel
def test_upload_sync(
    file_bindings,
    unversioned_repo,
    file_repository_factory,
    file_distribution_factory,
    random_artifact,
    download,
):
    """
    Verify that upload_sync adds content to an unversioned repository without a task and rejects
    versioned repositories.
    """
    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    path = str(uuid.uuid4())

    content = file_bindings.ContentFilesApi.upload_sync(
        artifact=random_artifact.pulp_href,
        relative_path=path,
        repository=unversioned_repo.pulp_href,
    )
    assert content.sha256 == random_artifact.sha256
    assert hashlib.sha256(download(distribution, path)).hexdigest() == random_artifact.sha256

    versions = file_bindings.RepositoriesFileVersionsApi.list(unversioned_repo.pulp_href)
    assert versions.count == 0

    versioned_repo = file_repository_factory()
    with pytest.raises(ApiException) as exc:
        file_bindings.ContentFilesApi.upload_sync(
            relative_path=str(uuid.uuid4()),
            artifact=random_artifact.pulp_href,
            repository=versioned_repo.pulp_href,
        )
    assert exc.value.status == 400


@pytest.mark.parallel
def test_upload_sync_file(
    file_bindings, unversioned_repo, file_distribution_factory, tmp_path, download
):
    """Verify that upload_sync accepts a file and creates its artifact."""
    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    path = str(uuid.uuid4())
    file = tmp_path / "file"
    file.write_bytes(os.urandom(128))
    expected_digest = hashlib.sha256(file.read_bytes()).hexdigest()

    content = file_bindings.ContentFilesApi.upload_sync(
        file=str(file), relative_path=path, repository=unversioned_repo.pulp_href
    )
    assert content.sha256 == expected_digest
    assert hashlib.sha256(download(distribution, path)).hexdigest() == expected_digest


@pytest.mark.parallel
def test_upload_sync_chunked(
    file_bindings,
    pulpcore_bindings,
    unversioned_repo,
    file_distribution_factory,
    gen_object_with_cleanup,
    tmp_path,
    download,
):
    """Verify that upload_sync accepts a chunked upload and deletes it afterwards."""
    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    path = str(uuid.uuid4())
    file_1 = tmp_path / "file.part1"
    file_1.write_bytes(os.urandom(128))
    file_2 = tmp_path / "file.part2"
    file_2.write_bytes(os.urandom(128))
    expected_digest = hashlib.sha256(file_1.read_bytes() + file_2.read_bytes()).hexdigest()

    upload = gen_object_with_cleanup(pulpcore_bindings.UploadsApi, {"size": 256})
    pulpcore_bindings.UploadsApi.update(
        upload_href=upload.pulp_href, file=str(file_1), content_range="bytes 0-127/256"
    )
    pulpcore_bindings.UploadsApi.update(
        upload_href=upload.pulp_href, file=str(file_2), content_range="bytes 128-255/256"
    )
    content = file_bindings.ContentFilesApi.upload_sync(
        upload=upload.pulp_href, relative_path=path, repository=unversioned_repo.pulp_href
    )
    assert content.sha256 == expected_digest
    assert hashlib.sha256(download(distribution, path)).hexdigest() == expected_digest
    with pytest.raises(pulpcore_bindings.module.ApiException):
        pulpcore_bindings.UploadsApi.read(upload.pulp_href)


### Pull-through ###


@pytest.mark.parallel
def test_pull_through_adds_content(
    file_bindings,
    pulpcore_bindings,
    unversioned_repo,
    file_distribution_factory,
    file_remote_factory,
    file_fixture_server,
    file_fixtures_root,
    write_3_iso_file_fixture_data_factory,
    monitor_task,
    download,
):
    """
    Verify that pull-through adds fetched content to an unversioned repository without a task or
    a version.
    """
    name = str(uuid.uuid4())
    write_3_iso_file_fixture_data_factory(name)
    expected_digest = hashlib.sha256((file_fixtures_root / name / "1.iso").read_bytes()).hexdigest()
    remote = file_remote_factory(url=file_fixture_server.make_url(f"/{name}/"))
    distribution = file_distribution_factory(
        repository=unversioned_repo.pulp_href, remote=remote.pulp_href
    )

    assert hashlib.sha256(download(distribution, "1.iso")).hexdigest() == expected_digest

    tasks = pulpcore_bindings.TasksApi.list(reserved_resources=unversioned_repo.pulp_href)
    assert tasks.count == 0
    versions = file_bindings.RepositoriesFileVersionsApi.list(unversioned_repo.pulp_href)
    assert versions.count == 0

    # Without the remote, the content can only be served from the repository
    monitor_task(
        file_bindings.DistributionsFileApi.partial_update(
            distribution.pulp_href, {"remote": None}
        ).task
    )
    assert hashlib.sha256(download(distribution, "1.iso")).hexdigest() == expected_digest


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


def _live_counts(repo_href, path):
    """Return (live leaf rows, live log rows) for a path via the manager shell."""
    import subprocess

    repo_uuid = repo_href.split("/")[-2]
    commands = (
        "from pulpcore.app.models import RepositoryContentArtifact, RepositoryContent;"
        "leaf = RepositoryContentArtifact.objects.filter("
        f"repository='{repo_uuid}', relative_path='{path}', is_dir=False).count();"
        "live = RepositoryContent.objects.filter("
        f"repository='{repo_uuid}', version_added__isnull=True, removed_seq__isnull=True).count();"
        "print(leaf, live)"
    )
    process = subprocess.run(
        ["pulpcore-manager", "shell", "-c", commands], capture_output=True, check=True
    )
    leaf, live = process.stdout.decode().split()
    return int(leaf), int(live)


def test_concurrent_upload_same_path_one_live_unit(
    file_bindings,
    unversioned_repo,
    file_distribution_factory,
    random_artifact_factory,
    download,
):
    """
    Concurrent uploads of different content to the same relative path leave exactly one live unit.

    Without the path index this race could leave two live units at one path (or none). The unique
    (pulp_domain, repository, relative_path) slot serializes the writers and the trigger tombstones
    the displaced content.
    """
    from concurrent.futures import ThreadPoolExecutor

    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    path = str(uuid.uuid4())
    artifacts = [random_artifact_factory() for _ in range(8)]

    def _upload(artifact):
        return file_bindings.ContentFilesApi.upload_sync(
            artifact=artifact.pulp_href,
            relative_path=path,
            repository=unversioned_repo.pulp_href,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_upload, artifacts))

    leaf_count, live_count = _live_counts(unversioned_repo.pulp_href, path)
    assert leaf_count == 1
    assert live_count == 1

    # The surviving unit is served, and its checksum matches one of the uploaded artifacts.
    served = hashlib.sha256(download(distribution, path)).hexdigest()
    assert served in {artifact.sha256 for artifact in artifacts}


def _names(body):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(body, "html.parser")
    # Drop the "../" parent-navigation link that the directory index always renders; the
    # test cares about the directory's own children.
    return {a.get_text() for a in soup.find_all("a")} - {"../"}


def test_directory_listing_immediate_children(
    file_bindings,
    unversioned_repo,
    file_distribution_factory,
    file_content_unit_with_name_factory,
    monitor_task,
    download,
):
    """A directory listing shows only immediate children (files and subdirs), served dynamically."""
    distribution = file_distribution_factory(repository=unversioned_repo.pulp_href)
    contents = [
        file_content_unit_with_name_factory("a/x.txt"),
        file_content_unit_with_name_factory("a/b/y.txt"),
        file_content_unit_with_name_factory("z.txt"),
    ]
    _modify(file_bindings, monitor_task, unversioned_repo, add=contents)

    root = _names(download(distribution, ""))
    assert "a/" in root
    assert "z.txt" in root
    assert "a/x.txt" not in root  # not a descendant, only immediate children
    assert "y.txt" not in root

    a_listing = _names(download(distribution, "a/"))
    assert a_listing == {"x.txt", "b/"}

    # No index.html was pre-generated for the directories.
    with pytest.raises(ClientResponseError) as exc:
        download(distribution, "a/index.html")
    assert exc.value.status == 404
