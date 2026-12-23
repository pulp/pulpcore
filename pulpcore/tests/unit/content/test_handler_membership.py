"""Database-backed checks of the content handler's repository membership lookups."""

import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp.test_utils import make_mocked_request
from aiohttp.web_exceptions import HTTPMovedPermanently
from asgiref.sync import sync_to_async
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils.http import http_date

from pulpcore.content.handler import Handler, PathNotResolved, _current_distribution
from pulpcore.plugin.models import (
    Content,
    ContentArtifact,
    Distribution,
    Publication,
    PublishedArtifact,
    Repository,
    RepositoryContent,
)

from pulp_file.app.models import FileDistribution

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db]


def _delete_tracked(tracked):
    # Distributions first, then repositories (cascading versions and memberships), then content.
    Distribution.objects.filter(pk__in=tracked["distributions"]).delete()
    Repository.objects.filter(pk__in=tracked["repositories"]).delete()
    Content.objects.filter(pk__in=tracked["contents"]).delete()


@pytest_asyncio.fixture
async def created(db):
    """
    Track the rows a test creates and delete exactly those afterwards.

    These tests build data through worker threads, so it is committed and not rolled back with the
    test transaction. Left behind, it changes row order and contents for later tests.
    """
    tracked = {"distributions": [], "repositories": [], "contents": []}
    yield tracked
    await sync_to_async(_delete_tracked)(tracked)


@pytest.fixture
def build_repository(created):
    @sync_to_async
    def _build_repository(*steps):
        """
        Create a repository with one version per step; return (repository, versions, contents).

        Each step is (paths_to_add, paths_to_remove). Versions are built through new_version() so
        both the content_ids array and the RepositoryContent intervals describe the membership.
        """
        repository = Repository.objects.create(name=str(uuid.uuid4()))
        created["repositories"].append(repository.pk)
        repository.CONTENT_TYPES = [Content]
        contents = {}
        versions = []
        for add, remove in steps:
            for path in add:
                content = Content.objects.create(pulp_type="core.content")
                created["contents"].append(content.pk)
                ContentArtifact.objects.create(content=content, relative_path=path)
                contents[path] = content
            with repository.new_version() as version:
                version.add_content(Content.objects.filter(pk__in=[contents[p].pk for p in add]))
                version.remove_content(
                    Content.objects.filter(pk__in=[contents[p].pk for p in remove])
                )
            versions.append(version)
        return repository, versions, contents

    return _build_repository


@pytest.fixture
def create_distribution(created):
    async def _create_distribution(repo_version=None, publication=None):
        name = str(uuid.uuid4())
        distribution = await Distribution.objects.acreate(
            name=name, base_path=name, repository_version=repo_version, publication=publication
        )
        created["distributions"].append(distribution.pk)
        return distribution

    return _create_distribution


@pytest.fixture
def serve(monkeypatch):
    """Serve a path from a distribution; return the ContentArtifact the handler picked."""

    async def _serve(distribution, path):
        served = AsyncMock(side_effect=lambda *args: next(a for a in args if hasattr(a, "pk")))
        monkeypatch.setattr(Handler, "_serve_content_artifact", served)
        monkeypatch.setattr(Handler, "_stream_content_artifact", served)
        monkeypatch.setattr(Handler, "_set_last_modified_header", AsyncMock())
        _current_distribution.set(distribution)
        full_path = f"{distribution.base_path}/{path}"
        request = make_mocked_request("GET", f"/pulp/content/{full_path}")
        return await Handler()._match_and_stream(full_path, request)

    return _serve


async def capture_sql(awaitable):
    """Capture SQL run by the ORM's worker thread while awaiting awaitable."""
    context = CaptureQueriesContext(connection)
    await sync_to_async(context.__enter__)()
    try:
        result = await awaitable
    finally:
        await sync_to_async(context.__exit__)(None, None, None)
    # captured_queries reads the calling thread's connection, so read it in the worker thread.
    queries = await sync_to_async(lambda: [q["sql"] for q in context.captured_queries])()
    return result, queries


def contentartifact_sql(queries):
    return [sql for sql in queries if 'FROM "core_contentartifact"' in sql]


async def test_list_directory_lists_only_version_content(build_repository, created):
    """Entries come only from the listed version, not from other repositories or no repository."""
    _, (version,), _ = await build_repository(
        (["org/a/a-1.0.jar", "org/b/index.html", "top.txt"], [])
    )
    _, (other_version,), _ = await build_repository((["org/c/c-1.0.jar", "org/a/a-2.0.jar"], []))
    # Exists as a ContentArtifact, but belongs to no repository version.
    orphan = await Content.objects.acreate(pulp_type="core.content")
    created["contents"].append(orphan.pk)
    await ContentArtifact.objects.acreate(content=orphan, relative_path="org/z.jar")

    directory_list, _, _ = await Handler().list_directory(version, None, "org/")
    assert directory_list == {"a/", "b/"}

    other_list, _, _ = await Handler().list_directory(other_version, None, "org/")
    assert other_list == {"c/", "a/"}


async def test_list_directory_excludes_removed_content(build_repository):
    """Content removed in a later version is listed only for the versions that contained it."""
    _, (version_1, version_2), _ = await build_repository(
        (["pkg/keep.rpm", "pkg/gone.rpm"], []),
        (["pkg/new.rpm"], ["pkg/gone.rpm"]),
    )

    listed_1, _, _ = await Handler().list_directory(version_1, None, "pkg/")
    listed_2, _, _ = await Handler().list_directory(version_2, None, "pkg/")

    assert listed_1 == {"keep.rpm", "gone.rpm"}
    assert listed_2 == {"keep.rpm", "new.rpm"}


async def test_list_directory_lists_dotted_directories(build_repository):
    _, (version,), _ = await build_repository(
        (["12.1.12/index.html", "12.1.12/a.txt", "top.txt"], [])
    )

    root, _, _ = await Handler().list_directory(version, None, "")
    nested, _, _ = await Handler().list_directory(version, None, "12.1.12/")

    assert root == {"12.1.12/", "top.txt"}
    assert nested == {"index.html", "a.txt"}


async def test_list_directory_query_uses_correlated_exists(build_repository):
    _, (version,), _ = await build_repository((["org/a/a-1.0.jar"], []))

    _, queries = await capture_sql(Handler().list_directory(version, None, "org/"))

    (sql,) = contentartifact_sql(queries)
    assert "EXISTS" in sql
    assert "unnest" not in sql.lower()
    assert "content_ids" not in sql


async def test_file_lookup_serves_only_version_content(
    serve, build_repository, create_distribution
):
    _, (version,), _ = await build_repository((["org/a.jar"], []))
    await build_repository((["org/other.jar"], []))
    distribution = await create_distribution(version)

    served = await serve(distribution, "org/a.jar")
    assert served.relative_path == "org/a.jar"

    # Another repository's content is never served, even though the ContentArtifact exists.
    with pytest.raises(PathNotResolved):
        await serve(distribution, "org/other.jar")


async def test_file_lookup_does_not_serve_removed_content(
    serve, build_repository, create_distribution
):
    _, (version_1, version_2), _ = await build_repository(
        (["pkg/gone.rpm"], []),
        ([], ["pkg/gone.rpm"]),
    )

    served = await serve(await create_distribution(version_1), "pkg/gone.rpm")
    assert served.relative_path == "pkg/gone.rpm"
    with pytest.raises(PathNotResolved):
        await serve(await create_distribution(version_2), "pkg/gone.rpm")


async def test_file_lookup_query_uses_correlated_exists(
    serve, build_repository, create_distribution
):
    _, (version,), _ = await build_repository((["org/a.jar"], []))
    distribution = await create_distribution(version)

    _, queries = await capture_sql(serve(distribution, "org/a.jar"))

    lookups = contentartifact_sql(queries)
    assert lookups
    for sql in lookups:
        assert "EXISTS" in sql
        assert "unnest" not in sql.lower()
        assert "content_ids" not in sql


@pytest.mark.parametrize("path", ["12.1.12/", "12.1.12"])
async def test_index_html_is_served_for_dotted_directory(
    serve, build_repository, create_distribution, path
):
    """A dotted final segment can still be a directory holding index.html."""
    _, (version,), _ = await build_repository((["12.1.12/index.html", "12.1.12/a.txt"], []))
    distribution = await create_distribution(version)

    served = await serve(distribution, path)

    assert served.relative_path == "12.1.12/index.html"


async def test_dotted_directory_without_index_redirects_to_listing(
    serve, build_repository, create_distribution
):
    _, (version,), _ = await build_repository((["12.1.12/a.txt"], []))
    distribution = await create_distribution(version)

    with pytest.raises(HTTPMovedPermanently):
        await serve(distribution, "12.1.12")


async def test_index_probe_ignores_other_repository_index(
    serve, build_repository, create_distribution
):
    _, (version,), _ = await build_repository((["docs/page.html"], []))
    await build_repository((["docs/index.html"], []))
    distribution = await create_distribution(version)

    with pytest.raises(HTTPMovedPermanently):
        # No index.html in this version, so the directory is listed instead.
        await serve(distribution, "docs")


async def test_index_probe_is_existence_only_with_limit(
    serve, build_repository, create_distribution
):
    _, (version,), _ = await build_repository((["docs/index.html"], []))
    distribution = await create_distribution(version)

    _, queries = await capture_sql(serve(distribution, "docs/"))

    probe = next(
        sql for sql in contentartifact_sql(queries) if "relative_path\" = 'docs/index.html'" in sql
    )
    assert probe.startswith('SELECT "core_contentartifact"."pulp_id"')
    assert probe.rstrip().endswith("LIMIT 1")
    assert "EXISTS" in probe
    assert "unnest" not in probe.lower()


async def test_unversioned_file_lookup_uses_path_index(serve, created):
    """Unversioned files are looked up in the path index, not by scanning ContentArtifact paths."""
    path = "com/example/mylib/1.0/mylib-1.0.jar"

    @sync_to_async
    def build():
        repository = Repository.objects.create(name=str(uuid.uuid4()), versioned=False)
        created["repositories"].append(repository.pk)
        repository.CONTENT_TYPES = [Content]
        content = Content.objects.create(pulp_type="core.content")
        created["contents"].append(content.pk)
        ContentArtifact.objects.create(content=content, relative_path=path)
        repository.new_version().add_content(Content.objects.filter(pk=content.pk))
        return repository

    repository = await build()
    name = str(uuid.uuid4())
    distribution = await Distribution.objects.acreate(
        name=name, base_path=name, repository=repository
    )
    created["distributions"].append(distribution.pk)

    served, queries = await capture_sql(serve(distribution, path))

    assert served.relative_path == path
    assert any('FROM "core_repositorycontentartifact"' in sql for sql in queries)
    assert not contentartifact_sql(queries)


async def test_unversioned_list_directory_uses_path_index(created):
    """Unversioned directories are listed from the path index, not by scanning ContentArtifacts."""

    @sync_to_async
    def build():
        repository = Repository.objects.create(name=str(uuid.uuid4()), versioned=False)
        created["repositories"].append(repository.pk)
        repository.CONTENT_TYPES = [Content]
        pks = []
        for path in ("top.txt", "org/a.jar", "org/b/c.jar"):
            content = Content.objects.create(pulp_type="core.content")
            created["contents"].append(content.pk)
            ContentArtifact.objects.create(content=content, relative_path=path)
            pks.append(content.pk)
        repository.new_version().add_content(Content.objects.filter(pk__in=pks))
        return repository.latest_version()

    membership = await build()

    (root, _, _), queries = await capture_sql(Handler().list_directory(membership, None, ""))
    nested, _, _ = await Handler().list_directory(membership, None, "org/")

    assert root == {"top.txt", "org/"}
    assert nested == {"a.jar", "b/"}
    assert any('FROM "core_repositorycontentartifact"' in sql for sql in queries)
    assert not contentartifact_sql(queries)


async def test_unversioned_last_modified_is_time_content_was_added(created):
    """Last-Modified of an unversioned file is when its content was added to the repository."""

    @sync_to_async
    def build():
        repository = Repository.objects.create(name=str(uuid.uuid4()), versioned=False)
        created["repositories"].append(repository.pk)
        repository.CONTENT_TYPES = [Content]
        content = Content.objects.create(pulp_type="core.content")
        created["contents"].append(content.pk)
        ca = ContentArtifact.objects.create(content=content, relative_path="a.txt")
        repository.new_version().add_content(Content.objects.filter(pk=content.pk))
        added = RepositoryContent.objects.get(repository=repository, content=content).pulp_created
        return ca, repository.latest_version(), added

    ca, membership, added = await build()
    headers = {}

    await Handler._set_last_modified_header(headers, ca=ca, rv=membership)

    assert headers["Last-Modified"] == http_date(added.timestamp())


@pytest.mark.parametrize("checkpoint", [True, False])
async def test_serving_does_not_load_content_ids(serve, build_repository, created, checkpoint):
    """Checkpoints and distributions of a version are served without the version's content_ids."""
    repository, (version,), _ = await build_repository((["a.txt"], []))

    @sync_to_async
    def publish_and_distribute():
        publication = Publication.objects.create(
            repository_version=version, complete=True, pass_through=True, checkpoint=checkpoint
        )
        # Checkpoints are only served once they are in the past.
        publication.pulp_created -= timedelta(seconds=10)
        publication.save()
        source = {"repository": repository} if checkpoint else {"repository_version": version}
        name = str(uuid.uuid4())
        distribution = FileDistribution.objects.create(
            name=name, base_path=name, checkpoint=checkpoint, **source
        )
        created["distributions"].append(distribution.pk)
        return distribution, Handler._format_checkpoint_timestamp(publication.pulp_created)

    distribution, timestamp = await publish_and_distribute()
    path = f"{timestamp}/a.txt" if checkpoint else "a.txt"

    served, queries = await capture_sql(serve(distribution, path))

    assert served.relative_path == "a.txt"
    assert not [sql for sql in queries if '"content_ids"' in sql]


async def publish(version):
    return await Publication.objects.acreate(
        repository_version=version, complete=True, pass_through=True
    )


async def test_published_file_is_served_without_listing_a_directory(
    serve, build_repository, create_distribution, monkeypatch
):
    _, (version,), _ = await build_repository((["pkg/a.rpm"], []))
    distribution = await create_distribution(publication=await publish(version))
    monkeypatch.setattr(Handler, "list_directory", AsyncMock(side_effect=AssertionError))

    served = await serve(distribution, "pkg/a.rpm")

    assert served.relative_path == "pkg/a.rpm"


async def test_published_directory_without_trailing_slash_redirects(
    serve, build_repository, create_distribution
):
    _, (version,), _ = await build_repository((["pkg/a.rpm"], []))
    distribution = await create_distribution(publication=await publish(version))

    with pytest.raises(HTTPMovedPermanently):
        await serve(distribution, "pkg")


async def test_published_index_html(serve, build_repository, create_distribution, monkeypatch):
    _, (version,), contents = await build_repository((["docs/index.html"], []))
    publication = await publish(version)
    await PublishedArtifact.objects.acreate(
        publication=publication,
        content_artifact=await ContentArtifact.objects.aget(content=contents["docs/index.html"]),
        relative_path="docs/index.html",
    )
    distribution = await create_distribution(publication=publication)
    monkeypatch.setattr(Handler, "list_directory", AsyncMock(side_effect=AssertionError))

    served = await serve(distribution, "docs/")

    assert served.relative_path == "docs/index.html"
    with pytest.raises(HTTPMovedPermanently):
        await serve(distribution, "docs")
