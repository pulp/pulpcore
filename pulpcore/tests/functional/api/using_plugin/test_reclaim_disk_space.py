"""Tests that perform actions over reclaim disk space."""

from urllib.parse import urljoin

import pytest

from pulpcore.client.pulp_file import FileRepositorySyncURL
from pulpcore.tests.functional.utils import download_file, get_files_in_manifest


@pytest.mark.parallel
def test_reclaim_immediate_content(
    pulpcore_bindings,
    file_bindings,
    file_repo,
    file_remote_ssl_factory,
    basic_manifest_path,
    monitor_task,
):
    """
    Test whether immediate repository content can be reclaimed
    and then re-populated back after sync.
    """
    remote = file_remote_ssl_factory(manifest_path=basic_manifest_path, policy="immediate")

    # sync the repository with immediate policy
    repository_sync_data = FileRepositorySyncURL(remote=remote.pulp_href)
    sync_response = file_bindings.RepositoriesFileApi.sync(
        file_repo.pulp_href, repository_sync_data
    )
    monitor_task(sync_response.task)

    # reclaim disk space
    reclaim_response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim(
        {"repo_hrefs": [file_repo.pulp_href]}
    )
    monitor_task(reclaim_response.task)

    # assert no artifacts left
    expected_files = list(get_files_in_manifest(remote.url))
    for f in expected_files:
        artifacts = pulpcore_bindings.ArtifactsApi.list(sha256=f[1]).count
        assert artifacts == 0

    # sync repo again
    repository_sync_data = FileRepositorySyncURL(remote=remote.pulp_href)
    sync_response = file_bindings.RepositoriesFileApi.sync(
        file_repo.pulp_href, repository_sync_data
    )
    monitor_task(sync_response.task)

    # assert re-sync populated missing artifacts
    for f in expected_files:
        artifacts = pulpcore_bindings.ArtifactsApi.list(sha256=f[1]).count
        assert artifacts == 1


@pytest.mark.parallel
def test_reclaim_with_version_keeplist(
    pulpcore_bindings,
    file_bindings,
    file_repo,
    file_remote_ssl_factory,
    basic_manifest_path,
    monitor_task,
):
    """Keep artifacts in selected versions while reclaiming removed content."""
    remote = file_remote_ssl_factory(manifest_path=basic_manifest_path, policy="immediate")
    monitor_task(
        file_bindings.RepositoriesFileApi.sync(
            file_repo.pulp_href, {"remote": remote.pulp_href}
        ).task
    )
    repo = file_bindings.RepositoriesFileApi.read(file_repo.pulp_href)
    contents = file_bindings.ContentFilesApi.list(
        repository_version=repo.latest_version_href
    ).results
    # The removed content remains in the earlier version but not the latest version.
    removed = contents[0]
    monitor_task(
        file_bindings.RepositoriesFileApi.modify(
            repo.pulp_href, {"remove_content_units": [removed.pulp_href]}
        ).task
    )
    repo = file_bindings.RepositoriesFileApi.read(file_repo.pulp_href)

    # Keep the latest version and the empty initial version.
    response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim(
        {
            "repo_hrefs": [repo.pulp_href],
            "repo_versions_keeplist": [repo.latest_version_href, f"{repo.versions_href}0/"],
        }
    )
    task = monitor_task(response.task)

    # Only the artifact absent from both kept versions can be reclaimed.
    for path, sha256, *_ in get_files_in_manifest(remote.url):
        assert pulpcore_bindings.ArtifactsApi.list(sha256=sha256).count == (
            0 if path == removed.relative_path else 1
        )
    report = next(
        report for report in task.progress_reports if report.code == "reclaim-space.artifact"
    )
    assert (report.total, report.done, report.state) == (1, 1, "completed")


@pytest.mark.parallel
def test_reclaim_keeps_uploaded_content(
    pulpcore_bindings, file_bindings, file_repo, tmp_path, monitor_task
):
    """Uploaded content without a remote remains available after reclaim."""
    # Uploaded content has no remote artifact from which it can be downloaded again.
    path = tmp_path / "uploaded.txt"
    path.write_text("uploaded content")
    content = file_bindings.ContentFilesApi.upload(relative_path=path.name, file=str(path))
    monitor_task(
        file_bindings.RepositoriesFileApi.modify(
            file_repo.pulp_href, {"add_content_units": [content.pulp_href]}
        ).task
    )

    response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim(
        {"repo_hrefs": [file_repo.pulp_href]}
    )
    task = monitor_task(response.task)
    report = next(
        report for report in task.progress_reports if report.code == "reclaim-space.artifact"
    )
    # No artifacts are eligible, and the upload stays linked to its artifact.
    assert (report.total, report.done, report.state) == (0, 0, "completed")
    assert file_bindings.ContentFilesApi.read(content.pulp_href).artifact == content.artifact


@pytest.fixture
def sync_repository_distribution(
    file_bindings,
    file_distribution_factory,
    file_remote_ssl_factory,
    file_repo_with_auto_publish,
    basic_manifest_path,
    monitor_task,
):
    def _sync_repository_distribution(policy="immediate"):
        remote = file_remote_ssl_factory(manifest_path=basic_manifest_path, policy=policy)

        repository_sync_data = FileRepositorySyncURL(remote=remote.pulp_href)
        sync_response = file_bindings.RepositoriesFileApi.sync(
            file_repo_with_auto_publish.pulp_href, repository_sync_data
        )
        monitor_task(sync_response.task)

        distribution = file_distribution_factory(repository=file_repo_with_auto_publish.pulp_href)

        return file_repo_with_auto_publish, remote, distribution

    return _sync_repository_distribution


@pytest.mark.parallel
def test_reclaim_on_demand_content(
    distribution_base_url,
    pulpcore_bindings,
    sync_repository_distribution,
    monitor_task,
):
    """
    Test whether on_demand repository content can be reclaimed
    and then re-populated back after client request.
    """
    repo, remote, distribution = sync_repository_distribution(policy="on_demand")

    distribution_base_url = distribution_base_url(distribution.base_url)
    content = get_files_in_manifest(urljoin(distribution_base_url, "PULP_MANIFEST")).pop()
    download_file(urljoin(distribution_base_url, content[0]))

    expected_files = get_files_in_manifest(remote.url)
    artifact_sha256 = get_file_by_path(content[0], expected_files)[1]
    assert 1 == pulpcore_bindings.ArtifactsApi.list(sha256=artifact_sha256).count

    # reclaim disk space
    reclaim_response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim(
        {"repo_hrefs": [repo.pulp_href]}
    )
    monitor_task(reclaim_response.task)

    assert 0 == pulpcore_bindings.ArtifactsApi.list(sha256=artifact_sha256).count

    download_file(urljoin(distribution_base_url, content[0]))

    assert 1 == pulpcore_bindings.ArtifactsApi.list(sha256=artifact_sha256).count


@pytest.mark.parallel
def test_immediate_reclaim_becomes_on_demand(
    distribution_base_url,
    pulpcore_bindings,
    sync_repository_distribution,
    monitor_task,
):
    """Tests if immediate content becomes like on_demand content after reclaim."""
    repo, remote, distribution = sync_repository_distribution()

    artifacts_before_reclaim = pulpcore_bindings.ArtifactsApi.list().count
    assert artifacts_before_reclaim > 0

    distribution_base_url = distribution_base_url(distribution.base_url)
    content = get_files_in_manifest(urljoin(distribution_base_url, "PULP_MANIFEST")).pop()
    # Populate cache
    download_file(urljoin(distribution_base_url, content[0]))

    reclaim_response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim(
        {"repo_hrefs": [repo.pulp_href]}
    )
    monitor_task(reclaim_response.task)

    expected_files = get_files_in_manifest(remote.url)
    artifact_sha256 = get_file_by_path(content[0], expected_files)[1]
    assert 0 == pulpcore_bindings.ArtifactsApi.list(sha256=artifact_sha256).count

    download_file(urljoin(distribution_base_url, content[0]))

    assert 1 == pulpcore_bindings.ArtifactsApi.list(sha256=artifact_sha256).count


def test_specified_all_repos(
    pulpcore_bindings,
    file_repository_factory,
    monitor_task,
):
    """Tests that specifying all repos w/ '*' properly grabs all the repos."""
    repos = [file_repository_factory().pulp_href.split("/")[-2] for _ in range(10)]

    reclaim_response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim({"repo_hrefs": ["*"]})
    task_status = monitor_task(reclaim_response.task)

    repos_locked = [
        r.split(":")[-1] for r in task_status.reserved_resources_record if "filerepository" in r
    ]
    assert len(repos) == len(repos_locked)
    assert set(repos) == set(repos_locked)


def get_file_by_path(path, files):
    try:
        return next(filter(lambda x: x[0] == path, files))
    except StopIteration:
        pytest.fail(f"Could not find a file with the path {path}")
