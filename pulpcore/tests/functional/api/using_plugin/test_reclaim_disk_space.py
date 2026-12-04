"""Tests that perform actions over reclaim disk space."""

from urllib.parse import urljoin, urlsplit

import pytest

from pulpcore.client.pulp_file import FileRepositorySyncURL
from pulpcore.tests.functional.utils import download_file, get_files_in_manifest


@pytest.mark.parallel
def test_reclaim_immediate_content(
    pulpcore_bindings,
    file_bindings,
    file_repo,
    file_remote_ssl_factory,
    file_fixture_server_ssl,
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
    repo = file_bindings.RepositoriesFileApi.read(file_repo.pulp_href)
    contents = file_bindings.ContentFilesApi.list(
        repository_version=repo.latest_version_href
    ).results
    assert contents

    # reclaim disk space
    reclaim_response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim(
        {"repo_hrefs": [file_repo.pulp_href]}
    )
    monitor_task(reclaim_response.task)

    # The content remains in the repository after its files are reclaimed.
    for content in contents:
        assert file_bindings.ContentFilesApi.read(content.pulp_href).pulp_href == content.pulp_href

    # sync repo again
    file_fixture_server_ssl.requests_record.clear()
    repository_sync_data = FileRepositorySyncURL(remote=remote.pulp_href)
    sync_response = file_bindings.RepositoriesFileApi.sync(
        file_repo.pulp_href, repository_sync_data
    )
    monitor_task(sync_response.task)

    # Assert re-sync downloaded the missing files again.
    requested_paths = {request.path for request in file_fixture_server_ssl.requests_record}
    expected_paths = {
        urljoin(urlsplit(remote.url).path, content.relative_path) for content in contents
    }
    assert expected_paths <= requested_paths


@pytest.mark.parallel
def test_reclaim_with_version_keeplist(
    pulpcore_bindings,
    file_bindings,
    file_repo,
    file_remote_ssl_factory,
    file_fixture_server_ssl,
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

    report = next(
        report for report in task.progress_reports if report.code == "reclaim-space.artifact"
    )
    assert (report.total, report.done, report.state) == (1, 1, "completed")

    # Only the file absent from both kept versions must be downloaded again.
    file_fixture_server_ssl.requests_record.clear()
    monitor_task(
        file_bindings.RepositoriesFileApi.sync(repo.pulp_href, {"remote": remote.pulp_href}).task
    )
    requested_paths = {request.path for request in file_fixture_server_ssl.requests_record}
    content_paths = {
        urljoin(urlsplit(remote.url).path, content.relative_path) for content in contents
    }
    assert requested_paths & content_paths == {
        urljoin(urlsplit(remote.url).path, removed.relative_path)
    }


@pytest.mark.parallel
def test_reclaim_keeps_uploaded_content(
    pulpcore_bindings,
    file_bindings,
    file_repo_with_auto_publish,
    file_distribution_factory,
    distribution_base_url,
    tmp_path,
    monitor_task,
):
    """Uploaded content without a remote remains available after reclaim."""
    # Uploaded content has no remote artifact from which it can be downloaded again.
    path = tmp_path / "uploaded.txt"
    path.write_text("uploaded content")
    content = file_bindings.ContentFilesApi.upload(relative_path=path.name, file=str(path))
    monitor_task(
        file_bindings.RepositoriesFileApi.modify(
            file_repo_with_auto_publish.pulp_href, {"add_content_units": [content.pulp_href]}
        ).task
    )
    distribution = file_distribution_factory(repository=file_repo_with_auto_publish.pulp_href)

    response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim(
        {"repo_hrefs": [file_repo_with_auto_publish.pulp_href]}
    )
    task = monitor_task(response.task)
    report = next(
        report for report in task.progress_reports if report.code == "reclaim-space.artifact"
    )
    # No artifacts are eligible, and the upload remains available to clients.
    assert (report.total, report.done, report.state) == (0, 0, "completed")
    url = urljoin(distribution_base_url(distribution.base_url), path.name)
    assert download_file(url).body == path.read_bytes()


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
    file_fixture_server_ssl,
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
    origin_path = urljoin(urlsplit(remote.url).path, content[0])
    before = count_requests(file_fixture_server_ssl, origin_path)
    url = urljoin(distribution_base_url, content[0])
    original = download_file(url).body
    first_download = count_requests(file_fixture_server_ssl, origin_path)
    assert first_download > before
    assert download_file(url).body == original
    assert count_requests(file_fixture_server_ssl, origin_path) == first_download

    # reclaim disk space
    reclaim_response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim(
        {"repo_hrefs": [repo.pulp_href]}
    )
    monitor_task(reclaim_response.task)

    assert download_file(url).body == original
    after_reclaim = count_requests(file_fixture_server_ssl, origin_path)
    assert after_reclaim > first_download
    assert download_file(url).body == original
    assert count_requests(file_fixture_server_ssl, origin_path) == after_reclaim


@pytest.mark.parallel
def test_immediate_reclaim_becomes_on_demand(
    distribution_base_url,
    pulpcore_bindings,
    file_fixture_server_ssl,
    sync_repository_distribution,
    monitor_task,
):
    """Tests if immediate content becomes like on_demand content after reclaim."""
    repo, remote, distribution = sync_repository_distribution()

    distribution_base_url = distribution_base_url(distribution.base_url)
    content = get_files_in_manifest(urljoin(distribution_base_url, "PULP_MANIFEST")).pop()
    origin_path = urljoin(urlsplit(remote.url).path, content[0])
    before = count_requests(file_fixture_server_ssl, origin_path)
    # Populate cache
    url = urljoin(distribution_base_url, content[0])
    original = download_file(url).body
    assert count_requests(file_fixture_server_ssl, origin_path) == before

    reclaim_response = pulpcore_bindings.RepositoriesReclaimSpaceApi.reclaim(
        {"repo_hrefs": [repo.pulp_href]}
    )
    monitor_task(reclaim_response.task)

    assert download_file(url).body == original
    after_reclaim = count_requests(file_fixture_server_ssl, origin_path)
    assert after_reclaim > before
    assert download_file(url).body == original
    assert count_requests(file_fixture_server_ssl, origin_path) == after_reclaim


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


def count_requests(server, path):
    return sum(request.path == path for request in server.requests_record)
