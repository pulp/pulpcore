import asyncio
import uuid
from base64 import b64encode
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from aiohttp.web_exceptions import HTTPForbidden, HTTPFound, HTTPMovedPermanently
from asgiref.sync import async_to_sync
from django.db import IntegrityError
from django_guid import clear_guid, set_guid

from pulpcore.app.models import AppStatus, HeaderContentGuard
from pulpcore.constants import TASK_STATES
from pulpcore.content.handler import (
    CheckpointListings,
    Handler,
    PathNotResolved,
    _current_distribution,
)
from pulpcore.exceptions import DigestValidationError
from pulpcore.plugin.models import (
    Artifact,
    Content,
    ContentArtifact,
    Distribution,
    Publication,
    PublishedArtifact,
    Remote,
    RemoteArtifact,
    Repository,
    RepositoryContent,
    RepositoryVersion,
)


@pytest.fixture
def download_result_mock(tmp_path):
    dr = Mock()
    dr.artifact_attributes = {"size": 0}
    for digest_type in Artifact.DIGEST_FIELDS:
        dr.artifact_attributes[digest_type] = "abc123"
    tmp_file = tmp_path / str(uuid.uuid4())
    tmp_file.write_text("abc123")
    dr.path = str(tmp_file)
    return dr


@pytest.fixture
def c1(db):
    return Content.objects.create()


@pytest.fixture
def ca1(c1):
    return ContentArtifact.objects.create(artifact=None, content=c1, relative_path="c1")


@pytest.fixture
def ra1(ca1):
    return Mock(content_artifact=ca1)


@pytest.fixture
def c2(db):
    return Content.objects.create()


@pytest.fixture
def ca2(c2):
    return ContentArtifact.objects.create(artifact=None, content=c2, relative_path="c1")


@pytest.fixture
def ra2(ca2):
    return Mock(content_artifact=ca2)


@pytest.fixture
def repo():
    return Repository.objects.create(name=str(uuid.uuid4()))


@pytest.fixture
def repo_version_1(repo):
    return RepositoryVersion.objects.create(repository=repo, number=1)


@pytest.fixture
def repo_version_2(repo):
    return RepositoryVersion.objects.create(repository=repo, number=2)


@pytest.fixture
def repo_version_3(repo):
    return RepositoryVersion.objects.create(repository=repo, number=3)


@pytest.fixture
def checkpoint_distribution(repo):
    return Distribution.objects.create(
        name=str(uuid.uuid4()), base_path=str(uuid.uuid4()), repository=repo, checkpoint=True
    )


@pytest.fixture
def checkpoint_publication_1(repo_version_1):
    publication = Publication.objects.create(repository_version=repo_version_1, checkpoint=True)
    # Avoid creating publications in the future, which would cause a 404
    publication.pulp_created = publication.pulp_created - timedelta(seconds=6)
    publication.save()

    return publication


@pytest.fixture
def noncheckpoint_publication(repo_version_2, checkpoint_publication_1):
    publication = Publication.objects.create(repository_version=repo_version_2, checkpoint=False)
    publication.pulp_created = checkpoint_publication_1.pulp_created + timedelta(seconds=2)
    publication.save()

    return publication


@pytest.fixture
def checkpoint_publication_2(repo_version_3, noncheckpoint_publication):
    publication = Publication.objects.create(repository_version=repo_version_3, checkpoint=True)
    publication.pulp_created = noncheckpoint_publication.pulp_created + timedelta(seconds=2)
    publication.save()

    return publication


def test_save_artifact(c1, ra1, download_result_mock):
    """Artifact needs to be created."""
    handler = Handler()
    content_artifacts = handler._save_artifact(download_result_mock, ra1)
    c1 = Content.objects.get(pk=c1.pk)
    assert content_artifacts is not None
    assert ra1.content_artifact.relative_path in content_artifacts
    artifact = content_artifacts[ra1.content_artifact.relative_path].artifact
    assert c1._artifacts.get().pk == artifact.pk


def test_save_artifact_artifact_already_exists(c2, ra1, ra2, download_result_mock):
    """Artifact turns out to already exist."""
    cch = Handler()
    new_content_artifacts = cch._save_artifact(download_result_mock, ra1)

    existing_content_artifacts = cch._save_artifact(download_result_mock, ra2)
    c2 = Content.objects.get(pk=c2.pk)
    assert ra1.content_artifact.relative_path in new_content_artifacts
    assert ra2.content_artifact.relative_path in existing_content_artifacts
    new_artifact = new_content_artifacts[ra1.content_artifact.relative_path]
    existing_artifact = existing_content_artifacts[ra2.content_artifact.relative_path]
    assert new_artifact.artifact.pk == existing_artifact.artifact.pk
    assert c2._artifacts.get().pk == existing_artifact.artifact.pk


# Test pull through features
@pytest.fixture
def remote123(db):
    return Remote.objects.create(name="123", url="https://123")


@pytest.fixture
def request123():
    return make_mocked_request("GET", "/c123", match_info={"path": "c123"})


@pytest.mark.asyncio
async def test_distribution_cache_is_request_scoped(aiohttp_client, monkeypatch, fake_domain):
    """Concurrent requests reuse their own distribution without leaking it to later requests."""
    distributions = {name: Distribution(name=name, base_path=name) for name in ("first", "second")}
    match_distribution = Mock(side_effect=lambda path, **kwargs: distributions[path.split("/")[0]])
    monkeypatch.setattr(Handler, "_match_distribution", match_distribution)
    monkeypatch.setattr(
        Distribution, "content_handler", lambda self, path: web.Response(text=self.base_path)
    )

    def permit(request, distribution):
        assert distribution.base_path == request.match_info["path"].split("/")[0]
        assert _current_distribution.get() is distribution
        return False

    monkeypatch.setattr(Handler, "_permit", Mock(side_effect=permit))
    barrier = asyncio.Barrier(2)

    async def get_guard(*args, **kwargs):
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return None

    cached = Mock(
        ADD_TRAILING_SLASH=True,
        exists=AsyncMock(return_value=0),
        get=AsyncMock(side_effect=get_guard),
        set=AsyncMock(),
    )
    content_handler = Handler()

    async def handle(request):
        base_key = await Handler.find_base_path_cached(request, cached)
        await Handler.auth_cached(request, cached, base_key)
        return await content_handler._match_and_stream(request.match_info["path"], request)

    app = web.Application()
    app.router.add_get("/{path:.+}", handle)
    client = await aiohttp_client(app)

    async def fetch(name):
        async with client.get(f"/{name}/c123") as response:
            assert response.status == 200
            assert await response.text() == name

    await asyncio.gather(*(fetch(name) for name in distributions))
    assert match_distribution.call_count == 2
    assert _current_distribution.get() is None

    cached.get = AsyncMock(return_value=None)
    for name in distributions:
        await fetch(name)
    assert match_distribution.call_count == 4


# pytest-django fixtures does not work when testing async code
async def create_artifact(tmp_path):
    tmp_file = tmp_path / str(uuid.uuid4())
    tmp_file.write_text(str(tmp_file))
    artifact = Artifact.init_and_validate(str(tmp_file))
    await artifact.asave()
    return artifact


async def create_content():
    return await Content.objects.acreate()


async def create_content_artifact(content):
    return await ContentArtifact.objects.acreate(
        artifact=None, content=content, relative_path="c123"
    )


async def create_remote():
    return await Remote.objects.acreate(name=str(uuid.uuid4()), url="https://123")


async def create_remote_artifact(remote, ca):
    return await RemoteArtifact.objects.acreate(
        remote=remote, url="https://123/c123", content_artifact=ca
    )


async def create_repository():
    return await Repository.objects.acreate(name=str(uuid.uuid4()))


async def create_distribution(remote, repository=None):
    name = str(uuid.uuid4())
    return await Distribution.objects.acreate(
        name=name, base_path=name, remote=remote, repository=repository
    )


# The list_directory tests below are synchronous so the rows they create stay in the test
# transaction and are rolled back. async_to_sync runs the handler's queries on this thread.
@pytest.mark.django_db
@pytest.mark.parametrize("use_publication", (False, True))
def test_list_directory_metadata(tmp_path, use_publication):
    """Directory metadata is derived from its descendants without a directory size."""
    old_timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    new_timestamp = datetime(2026, 1, 2, tzinfo=timezone.utc)
    repository = Repository.objects.create(name=str(uuid.uuid4()))
    repo_version = RepositoryVersion.objects.create(repository=repository, number=1)
    publication = Publication.objects.create(repository_version=repo_version)

    for path, timestamp, size in (
        ("directory/old.rpm", old_timestamp, None),
        ("directory/new.rpm", new_timestamp, 20),
        ("file.rpm", old_timestamp, 10),
    ):
        artifact = None
        if size is not None:
            artifact_file = tmp_path / str(uuid.uuid4())
            artifact_file.write_text(uuid.uuid4().hex[:size])
            artifact = Artifact.init_and_validate(str(artifact_file))
            artifact.save()
        content = Content.objects.create()
        content_artifact = ContentArtifact.objects.create(
            artifact=artifact, content=content, relative_path=path
        )
        membership = RepositoryContent.objects.create(
            content=content, repository=repository, version_added=repo_version
        )
        membership.pulp_created = timestamp
        membership.save(update_fields=("pulp_created",))
        PublishedArtifact.objects.create(
            publication=publication, content_artifact=content_artifact, relative_path=path
        )

    source = (None, publication) if use_publication else (repo_version, None)
    directory_list, dates, sizes = async_to_sync(Handler().list_directory)(*source, "")

    assert directory_list == {"directory/", "file.rpm"}
    assert dates["directory/"] == new_timestamp
    assert "directory/" not in sizes
    assert sizes["file.rpm"] == 10


@pytest.mark.django_db
def test_list_directory_on_demand_sizes():
    """On-demand files take their size from a remote artifact that knows it."""
    repository = Repository.objects.create(name=str(uuid.uuid4()))
    repo_version = RepositoryVersion.objects.create(repository=repository, number=1)
    publication = Publication.objects.create(repository_version=repo_version)
    remote = Remote.objects.create(name=str(uuid.uuid4()), url="https://123")

    for path, size in (("known.rpm", 42), ("unknown.rpm", None)):
        content_artifact = ContentArtifact.objects.create(
            artifact=None, content=Content.objects.create(), relative_path=path
        )
        RemoteArtifact.objects.create(
            remote=remote, url=f"https://123/{path}", content_artifact=content_artifact, size=size
        )
        PublishedArtifact.objects.create(
            publication=publication, content_artifact=content_artifact, relative_path=path
        )

    directory_list, _, sizes = async_to_sync(Handler().list_directory)(None, publication, "")

    assert directory_list == {"known.rpm", "unknown.rpm"}
    assert sizes == {"known.rpm": 42}


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_publication_listing_uses_repository_content_date():
    """Publication dates fall back to repo dates, aggregated across directory children."""
    older_repository_date = datetime(2026, 1, 1, tzinfo=timezone.utc)
    newer_repository_date = datetime(2026, 1, 3, tzinfo=timezone.utc)
    publication_date = datetime(2026, 1, 4, tzinfo=timezone.utc)
    repository = await create_repository()
    repo_version = await RepositoryVersion.objects.acreate(repository=repository, number=1)
    publication = await Publication.objects.acreate(repository_version=repo_version)

    for path, repository_date in (
        ("packages/file.rpm", older_repository_date),
        ("packages/nested/file.rpm", newer_repository_date),
    ):
        content = await create_content()
        content_artifact = await create_content_artifact(content)
        membership = await RepositoryContent.objects.acreate(
            content=content, repository=repository, version_added=repo_version
        )
        membership.pulp_created = repository_date
        await membership.asave(update_fields=("pulp_created",))

        published_artifact = await PublishedArtifact.objects.acreate(
            publication=publication,
            content_artifact=content_artifact,
            relative_path=path,
        )
        published_artifact.pulp_created = publication_date
        await published_artifact.asave(update_fields=("pulp_created",))

    directory_list, dates, _ = await Handler().list_directory(None, publication, "")

    assert directory_list == {"packages/"}
    assert dates["packages/"] == newer_repository_date

    child_list, child_dates, _ = await Handler().list_directory(None, publication, "packages/")

    assert child_list == {"file.rpm", "nested/"}
    assert child_dates["file.rpm"] == older_repository_date
    assert child_dates["nested/"] == newer_repository_date


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_pull_through_remote_artifact_exists(request123, tmp_path):
    """Remote Artifact already exists, stream or serve associated content."""
    handler = Handler()
    handler._stream_content_artifact = AsyncMock()

    # Setup content w/ remote artifact
    content = await create_content()
    ca = await create_content_artifact(content)
    remote = await create_remote()
    await create_remote_artifact(remote, ca)
    distro = await create_distribution(remote)

    # Check that the handler finds the on-demand CA and calls the stream method
    try:
        await handler._match_and_stream(f"{distro.base_path}/c123", request123)
        handler._stream_content_artifact.assert_called_once()
        assert ca in handler._stream_content_artifact.call_args[0]

        # Manually save artifact for content_artifact
        tmp_file = tmp_path / str(uuid.uuid4())
        tmp_file.write_text(str(tmp_file))
        artifact = Artifact.init_and_validate(str(tmp_file))
        await artifact.asave()

        ca.artifact = artifact
        await ca.asave()
        handler._serve_content_artifact = AsyncMock()

        # Check that the handler finds the CA and calls the serve method
        await handler._match_and_stream(f"{distro.base_path}/c123", request123)
        handler._serve_content_artifact.assert_called_once()
        assert ca in handler._serve_content_artifact.call_args[0]
    finally:
        # Cleanup since this test isn't using fixtures
        await content.adelete()
        await remote.adelete()
        await distro.adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_pull_through_new_remote_artifacts(request123, monkeypatch):
    """Remote Artifact doesn't exist, create and stream content."""
    handler = Handler()
    handler._stream_remote_artifact = AsyncMock()

    remote = await create_remote()
    monkeypatch.setattr(Remote, "get_remote_artifact_content_type", Mock(return_value=Content))
    distro = await create_distribution(remote)

    try:
        await handler._match_and_stream(f"{distro.base_path}/c123", request123)
        remote.get_remote_artifact_content_type.assert_called_once_with("c123")
        handler._stream_remote_artifact.assert_called_once()

        args, kwargs = handler._stream_remote_artifact.call_args
        assert kwargs.get("save_artifact", None) is True
        ra = args[2]
        assert isinstance(ra, RemoteArtifact)
        assert ra.remote == remote
        assert ra.url == f"{remote.url}/c123"
        assert ra.content_artifact.relative_path == "c123"
    finally:
        await remote.adelete()
        await distro.adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_pull_through_metadata_file(request123, monkeypatch):
    """Requested path is for a metadata file. Don't save response."""
    handler = Handler()
    handler._stream_remote_artifact = AsyncMock()

    remote = await create_remote()
    monkeypatch.setattr(Remote, "get_remote_artifact_content_type", Mock(return_value=None))
    distro = await create_distribution(remote)

    try:
        await handler._match_and_stream(f"{distro.base_path}/c123", request123)
        remote.get_remote_artifact_content_type.assert_called_once_with("c123")
        handler._stream_remote_artifact.assert_called_once()

        _, kwargs = handler._stream_remote_artifact.call_args
        assert kwargs.get("save_artifact", None) is False
    finally:
        await remote.adelete()
        await distro.adelete()


def test_pull_through_save_single_artifact_content(
    remote123, request123, download_result_mock, monkeypatch
):
    """Ensure single-artifact content is properly saved on pull-through."""
    handler = Handler()
    remote123.get_remote_artifact_content_type = Mock(return_value=Content)
    content_init_mock = Mock(return_value=Content())
    monkeypatch.setattr(Content, "init_from_artifact_and_relative_path", content_init_mock)
    ca = ContentArtifact(relative_path="c123")
    ra = RemoteArtifact(url=f"{remote123.url}/c123", remote=remote123, content_artifact=ca)

    # Content is saved during handler._save_artifact
    content_artifacts = handler._save_artifact(download_result_mock, ra, request=request123)
    artifact = content_artifacts[ra.content_artifact.relative_path].artifact

    remote123.get_remote_artifact_content_type.assert_called_once_with("c123")
    content_init_mock.assert_called_once_with(artifact, "c123")

    # Assert the CA and RA are properly saved
    ca = artifact.content_memberships.first()
    assert ca.content is not None
    assert ca.relative_path == "c123"
    ra = RemoteArtifact.objects.filter(
        url=f"{remote123.url}/c123", remote=remote123, content_artifact=ca
    ).first()
    assert ra is not None


def test_pull_through_save_multi_artifact_content(
    remote123, request123, download_result_mock, monkeypatch, tmp_path
):
    """Ensure multi-artifact content is properly saved on pull-through."""
    handler = Handler()
    remote123.get_remote_artifact_content_type = Mock(return_value=Content)

    tmp_file = tmp_path / str(uuid.uuid4())
    tmp_file.write_text(str(tmp_file))
    artifact123 = Artifact.init_and_validate(str(tmp_file))
    artifact123.save()

    def content_init(art, path):
        return Content(), {path: artifact123, path + "abc": art}

    monkeypatch.setattr(Content, "init_from_artifact_and_relative_path", content_init)
    ca = ContentArtifact(relative_path="c123")
    ra = RemoteArtifact(url=f"{remote123.url}/c123", remote=remote123, content_artifact=ca)

    content_artifacts = handler._save_artifact(download_result_mock, ra, request123)
    ca1 = content_artifacts["c123"]
    ca2 = content_artifacts["c123abc"]
    assert ca1.content is not None
    assert ca2.content == ca1.content
    assert ca1.artifact == artifact123

    artifacts = set(ca1.content._artifacts.all())
    assert len(artifacts) == 2
    assert {ca2.artifact, artifact123} == artifacts


def test_pull_through_save_single_artifact_on_demand_content(
    remote123, request123, download_result_mock, monkeypatch
):
    """Ensure single-artifact content is properly saved on pull-through."""
    handler = Handler()
    remote123.get_remote_artifact_content_type = Mock(return_value=Content)
    content = Content.objects.create()
    content.save = Mock(side_effect=IntegrityError)
    content_init_mock = Mock(return_value=content)
    monkeypatch.setattr(Content, "init_from_artifact_and_relative_path", content_init_mock)
    monkeypatch.setattr(Content.objects, "get", Mock(return_value=content))
    ca = ContentArtifact(relative_path="c123")
    ra = RemoteArtifact(url=f"{remote123.url}/c123", remote=remote123, content_artifact=ca)

    # Content is saved during handler._save_artifact
    content_artifacts = handler._save_artifact(download_result_mock, ra, request=request123)
    artifact = content_artifacts[ra.content_artifact.relative_path].artifact

    remote123.get_remote_artifact_content_type.assert_called_once_with("c123")
    content_init_mock.assert_called_once_with(artifact, "c123")
    content.save.assert_called_once()
    Content.objects.get.assert_called_once()

    # Assert the CA and RA are properly saved
    ca = artifact.content_memberships.first()
    assert ca.content == content
    assert ca.relative_path == "c123"
    ra = RemoteArtifact.objects.filter(
        url=f"{remote123.url}/c123", remote=remote123, content_artifact=ca
    ).first()
    assert ra is not None

    # Test on-demand were CA is updated with downloaded artifact
    ra.delete()
    ca.artifact = None
    ca.save()

    ca = ContentArtifact(relative_path="c123")
    ra = RemoteArtifact(url=f"{remote123.url}/c123", remote=remote123, content_artifact=ca)
    content_artifacts = handler._save_artifact(download_result_mock, ra, request=request123)
    assert artifact == content_artifacts[ra.content_artifact.relative_path].artifact

    # Assert the CA and RA are properly saved
    ca = artifact.content_memberships.first()
    assert ca.content == content
    assert ca.relative_path == "c123"
    ra = RemoteArtifact.objects.filter(
        url=f"{remote123.url}/c123", remote=remote123, content_artifact=ca
    ).first()
    assert ra is not None


@pytest.mark.django_db
def test_handle_checkpoint_listing(
    monkeypatch,
    checkpoint_distribution,
    checkpoint_publication_1,
    noncheckpoint_publication,
    checkpoint_publication_2,
):
    """Checkpoint listing is generated correctly."""
    # Extract the pulp_created timestamps
    checkpoint_pub_1_ts = Handler._format_checkpoint_timestamp(
        checkpoint_publication_1.pulp_created
    )
    noncheckpoint_pub_ts = Handler._format_checkpoint_timestamp(
        noncheckpoint_publication.pulp_created
    )
    checkpoint_pub_2_ts = Handler._format_checkpoint_timestamp(
        checkpoint_publication_2.pulp_created
    )

    # Mock the render_html function to capture the checkpoint list
    original_render_html = Handler.render_html
    checkpoint_list = None

    def mock_render_html(directory_list, dates=None, path=None):
        nonlocal checkpoint_list
        html = original_render_html(directory_list, dates=dates, path=path)
        checkpoint_list = directory_list
        return html

    render_html_mock = Mock(side_effect=mock_render_html)
    monkeypatch.setattr(Handler, "render_html", render_html_mock)

    with pytest.raises(CheckpointListings):
        Handler._select_checkpoint_publication(checkpoint_distribution, "")
    assert len(checkpoint_list) == 2
    assert f"{checkpoint_pub_1_ts}/" in checkpoint_list, (
        f"{checkpoint_pub_1_ts} not found in error body"
    )
    assert f"{checkpoint_pub_2_ts}/" in checkpoint_list, (
        f"{checkpoint_pub_2_ts} not found in error body"
    )
    assert f"{noncheckpoint_pub_ts}/" not in checkpoint_list, (
        f"{noncheckpoint_pub_ts} found in error body"
    )


@pytest.mark.django_db
def test_handle_checkpoint_exact_ts(
    checkpoint_distribution,
    checkpoint_publication_1,
    noncheckpoint_publication,
    checkpoint_publication_2,
):
    """Checkpoint is correctly served when using exact timestamp."""
    checkpoint_pub_2_ts = Handler._format_checkpoint_timestamp(
        checkpoint_publication_2.pulp_created
    )
    publication = Handler._select_checkpoint_publication(
        checkpoint_distribution, f"{checkpoint_pub_2_ts}/"
    )

    assert publication is not None
    assert publication == checkpoint_publication_2


@pytest.mark.django_db
def test_handle_checkpoint_invalid_ts(
    checkpoint_distribution,
    checkpoint_publication_1,
):
    """Invalid checkpoint timestamp raises PathNotResolved."""
    with pytest.raises(PathNotResolved):
        Handler._select_checkpoint_publication(checkpoint_distribution, "99990115T181699Z/")

    with pytest.raises(PathNotResolved):
        Handler._select_checkpoint_publication(checkpoint_distribution, "invalid_ts/")


@pytest.mark.django_db
def test_handle_checkpoint_arbitrary_ts(
    checkpoint_distribution,
    checkpoint_publication_1,
    noncheckpoint_publication,
    checkpoint_publication_2,
):
    """Checkpoint is correctly served when using an arbitrary timestamp."""
    request_ts = Handler._format_checkpoint_timestamp(
        checkpoint_publication_1.pulp_created + timedelta(seconds=3)
    )
    with pytest.raises(HTTPMovedPermanently) as excinfo:
        Handler._select_checkpoint_publication(checkpoint_distribution, f"{request_ts}/")
    redirect_location = excinfo.value.location

    with pytest.raises(HTTPMovedPermanently) as excinfo:
        Handler._redirect_sub_path(
            f"{checkpoint_distribution.base_path}"
            f"/{Handler._format_checkpoint_timestamp(checkpoint_publication_1.pulp_created)}/"
        )
    expected_location = excinfo.value.location

    assert redirect_location == expected_location, (
        f"Unexpected redirect location: {redirect_location}"
    )


@pytest.mark.django_db
def test_handle_checkpoint_before_first_ts(
    checkpoint_distribution,
    checkpoint_publication_1,
):
    """Checkpoint timestamp before the first checkpoint raises PathNotResolved.."""
    request_ts = Handler._format_checkpoint_timestamp(
        checkpoint_publication_1.pulp_created - timedelta(seconds=1)
    )
    with pytest.raises(PathNotResolved):
        Handler._select_checkpoint_publication(checkpoint_distribution, f"{request_ts}/")


def _create_content_artifact(tmp_path, relative_path):
    file = tmp_path / str(uuid.uuid4())
    file.write_text(str(uuid.uuid4()))
    artifact = Artifact.init_and_validate(str(file))
    artifact.save()
    return ContentArtifact.objects.create(
        artifact=artifact, content=Content.objects.create(), relative_path=relative_path
    )


@pytest.mark.django_db
def test_handle_checkpoint_content_redirect(
    tmp_path,
    checkpoint_distribution,
    checkpoint_publication_1,
    noncheckpoint_publication,
):
    """Content files of a checkpoint are redirected to their digest-based path."""
    ca = _create_content_artifact(tmp_path, "f.deb")
    PublishedArtifact.objects.create(
        relative_path="pool/f.deb", content_artifact=ca, publication=checkpoint_publication_1
    )
    sha256 = ca.artifact.sha256

    # Arbitrary timestamps are redirected to the digest-based path too
    for created in (
        checkpoint_publication_1.pulp_created,
        checkpoint_publication_1.pulp_created + timedelta(seconds=1),
    ):
        request_ts = Handler._format_checkpoint_timestamp(created)
        with pytest.raises(HTTPFound) as excinfo:
            Handler._select_checkpoint_publication(
                checkpoint_distribution, f"{request_ts}/pool/f.deb"
            )
        assert str(excinfo.value.location).endswith(
            f"/{checkpoint_distribution.base_path}/sha256/{sha256}/f.deb"
        )

    assert Handler._find_checkpoint_content(checkpoint_distribution, sha256, "f.deb") == ca
    assert Handler._find_checkpoint_content(checkpoint_distribution, sha256, "g.deb") is None

    # Files published only by non-checkpoint publications are not served
    other_ca = _create_content_artifact(tmp_path, "g.deb")
    PublishedArtifact.objects.create(
        relative_path="pool/g.deb", content_artifact=other_ca, publication=noncheckpoint_publication
    )
    assert (
        Handler._find_checkpoint_content(checkpoint_distribution, other_ca.artifact.sha256, "g.deb")
        is None
    )


@pytest.mark.django_db
def test_handle_checkpoint_on_demand_content(checkpoint_distribution, checkpoint_publication_1):
    """On-demand content files are not redirected to a digest-based path."""
    ca = ContentArtifact.objects.create(
        artifact=None, content=Content.objects.create(), relative_path="f.deb"
    )
    PublishedArtifact.objects.create(
        relative_path="pool/f.deb", content_artifact=ca, publication=checkpoint_publication_1
    )

    request_ts = Handler._format_checkpoint_timestamp(checkpoint_publication_1.pulp_created)
    publication = Handler._select_checkpoint_publication(
        checkpoint_distribution, f"{request_ts}/pool/f.deb"
    )
    assert publication == checkpoint_publication_1

    request_ts = Handler._format_checkpoint_timestamp(
        checkpoint_publication_1.pulp_created + timedelta(seconds=1)
    )
    with pytest.raises(HTTPMovedPermanently):
        Handler._select_checkpoint_publication(checkpoint_distribution, f"{request_ts}/pool/f.deb")


@pytest.mark.django_db
def test_handle_checkpoint_pass_through_content(
    tmp_path,
    repo,
    repo_version_1,
    repo_version_2,
    checkpoint_distribution,
):
    """Pass-through checkpoints serve the content of their repository version by digest."""
    ca = _create_content_artifact(tmp_path, "dir/f.txt")
    RepositoryContent.objects.create(
        repository=repo,
        content=ca.content,
        version_added=repo_version_1,
        version_removed=repo_version_2,
    )
    sha256 = ca.artifact.sha256

    Publication.objects.create(
        repository_version=repo_version_2, checkpoint=True, pass_through=True
    )
    assert Handler._find_checkpoint_content(checkpoint_distribution, sha256, "f.txt") is None

    publication = Publication.objects.create(
        repository_version=repo_version_1, checkpoint=True, pass_through=True
    )
    assert Handler._find_checkpoint_content(checkpoint_distribution, sha256, "f.txt") == ca

    request_ts = Handler._format_checkpoint_timestamp(publication.pulp_created)
    with pytest.raises(HTTPFound):
        Handler._select_checkpoint_publication(checkpoint_distribution, f"{request_ts}/dir/f.txt")


@pytest.mark.django_db
def test_handle_checkpoint_other_repository_content(
    tmp_path, checkpoint_distribution, checkpoint_publication_1
):
    """Files in another repository's checkpoints are not served by digest."""
    other_repo = Repository.objects.create(name=str(uuid.uuid4()))
    other_version = RepositoryVersion.objects.create(repository=other_repo, number=1)
    other_publication = Publication.objects.create(
        repository_version=other_version, checkpoint=True
    )
    ca = _create_content_artifact(tmp_path, "f.deb")
    sha256 = ca.artifact.sha256

    PublishedArtifact.objects.create(
        relative_path="pool/f.deb", content_artifact=ca, publication=other_publication
    )
    assert Handler._find_checkpoint_content(checkpoint_distribution, sha256, "f.deb") is None

    PublishedArtifact.objects.create(
        relative_path="pool/f.deb", content_artifact=ca, publication=checkpoint_publication_1
    )
    assert Handler._find_checkpoint_content(checkpoint_distribution, sha256, "f.deb") == ca


@pytest.mark.django_db
def test_handle_checkpoint_digest_url_is_guarded(
    tmp_path, checkpoint_distribution, checkpoint_publication_1
):
    """The distribution's content guard also protects its digest-based URLs."""
    ca = _create_content_artifact(tmp_path, "f.deb")
    PublishedArtifact.objects.create(
        relative_path="pool/f.deb", content_artifact=ca, publication=checkpoint_publication_1
    )
    checkpoint_distribution.content_guard = HeaderContentGuard.objects.create(
        name=str(uuid.uuid4()), header_name="x-token", header_value="secret"
    )
    checkpoint_distribution.save()
    path = f"{checkpoint_distribution.base_path}/sha256/{ca.artifact.sha256}/f.deb"
    handler = Handler()
    handler._serve_content_artifact = AsyncMock()

    def get(headers=None):
        # Each request gets its own context, as in the content app.
        request = make_mocked_request("GET", f"/{path}", headers=headers)
        return copy_context().run(async_to_sync(handler._match_and_stream), path, request)

    with pytest.raises(HTTPForbidden):
        get()
    handler._serve_content_artifact.assert_not_called()

    get(headers={"x-token": b64encode(b"secret").decode()})
    assert handler._serve_content_artifact.call_args[0][0] == ca


@pytest.mark.django_db
def test_handle_checkpoint_redirects_escape_paths(
    tmp_path,
    checkpoint_distribution,
    checkpoint_publication_1,
):
    """Characters that have a meaning in URLs are escaped in checkpoint redirects."""
    ca = _create_content_artifact(tmp_path, "a#b?c%41.deb")
    PublishedArtifact.objects.create(
        relative_path="pool/a#b?c%41.deb", content_artifact=ca, publication=checkpoint_publication_1
    )
    request_ts = Handler._format_checkpoint_timestamp(checkpoint_publication_1.pulp_created)
    with pytest.raises(HTTPFound) as excinfo:
        Handler._select_checkpoint_publication(
            checkpoint_distribution, f"{request_ts}/pool/a#b?c%41.deb"
        )
    assert str(excinfo.value.location).endswith(f"/sha256/{ca.artifact.sha256}/a%23b%3Fc%2541.deb")

    request_ts = Handler._format_checkpoint_timestamp(
        checkpoint_publication_1.pulp_created + timedelta(seconds=1)
    )
    with pytest.raises(HTTPMovedPermanently) as excinfo:
        Handler._select_checkpoint_publication(checkpoint_distribution, f"{request_ts}/x%41y.txt")
    assert str(excinfo.value.location).endswith("/x%2541y.txt")


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_pull_through_repository_add(request123, monkeypatch):
    """Test that repository adding is called when supported."""
    handler = Handler()
    handler._stream_content_artifact = AsyncMock()

    content = await create_content()
    ca = await create_content_artifact(content)
    remote = await create_remote()
    await create_remote_artifact(remote, ca)
    repo = await create_repository()
    monkeypatch.setattr(Remote, "get_remote_artifact_content_type", Mock(return_value=Content))
    monkeypatch.setattr(Repository, "async_pull_through_add_content", AsyncMock())
    distro = await create_distribution(remote, repository=repo)

    try:
        # Assert with Repository.PULL_THROUGH_SUPPORTED=False the method isn't called
        await handler._match_and_stream(f"{distro.base_path}/c123", request123)
        handler._stream_content_artifact.assert_called_once()
        assert ca in handler._stream_content_artifact.call_args[0]
        repo.async_pull_through_add_content.assert_not_called()

        # Now set PULL_THROUGH_SUPPORTED=True and see the method is called with CA
        monkeypatch.setattr(Repository, "PULL_THROUGH_SUPPORTED", True)
        handler._stream_content_artifact.reset_mock()
        await handler._match_and_stream(f"{distro.base_path}/c123", request123)
        handler._stream_content_artifact.assert_called_once()
        assert ca in handler._stream_content_artifact.call_args[0]
        repo.async_pull_through_add_content.assert_called_once()
        assert ca in repo.async_pull_through_add_content.call_args[0]
    finally:
        await content.adelete()
        await repo.adelete()
        await remote.adelete()
        await distro.adelete()


@pytest_asyncio.fixture
async def app_status(monkeypatch):
    monkeypatch.setattr(AppStatus.objects, "_current_app_status", None)
    app_status = await AppStatus.objects.acreate(app_type="api", name="test_runner")
    yield app_status
    await app_status.adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
@pytest.mark.parametrize("repeat", (1, 2))
async def test_app_status_fixture_is_reusable(app_status, repeat):
    # testing this because AppStatus handles global process state
    assert app_status


def test_render_html_colon_in_name():
    """Links with colons in the name should use './' prefix to avoid being treated as a scheme."""
    html = Handler.render_html(["copr-pull-requests:pr:3825/"])
    assert '<a href="./copr-pull-requests:pr:3825/">copr-pull-requests:pr:3825/</a>' in html


def test_render_html_normal_name():
    """Normal directory names should also get the './' prefix."""
    html = Handler.render_html(["simple-dir/"])
    assert '<a href="./simple-dir/">simple-dir/</a>' in html


def test_render_html_formats_escaped_names_and_metadata():
    name = "a&b.jar"
    html = Handler.render_html(
        [name],
        dates={name: datetime(2026, 10, 22, 12, 34)},
        sizes={name: 1_200},
    )

    escaped_name = "a&amp;b.jar"
    expected_row = (
        f'<a href="./{escaped_name}">{escaped_name}</a>'
        f"{' ' * (100 - len(escaped_name))}22-Oct-2026 12:34  1.2 kB\n"
    )
    assert expected_row in html


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_async_pull_through_add(ca1, monkeypatch, app_status):
    set_guid(uuid.uuid4())  # required for creating a task, no easily mockable
    monkeypatch.setattr(
        "pulpcore.tasking.tasks.async_are_resources_available", AsyncMock(return_value=True)
    )
    monkeypatch.setattr("pulpcore.tasking.tasks.wakeup_worker", Mock())

    repo = await Repository.objects.acreate(name=str(uuid.uuid4()))
    try:
        task = await repo.async_pull_through_add_content(ca1)
        assert task.state == TASK_STATES.COMPLETED
    except Exception as e:
        task = None
        assert e is None
    finally:
        clear_guid()
        await repo.adelete()
        if task:
            await task.adelete()


@pytest.fixture
def digest_failure_downloader(monkeypatch):
    class FailingDownloader:
        path = None

        async def handle_data(self, data):
            pass

        async def finalize(self):
            pass

        async def run(self, extra_data=None):
            raise DigestValidationError("actual", "expected", url="https://123/c123")

    monkeypatch.setattr(Remote, "get_downloader", lambda self, **kwargs: FailingDownloader())
    close_mock = Mock()
    monkeypatch.setattr("pulpcore.content.handler.close_tcp_connection", close_mock)
    return close_mock


def _failing_stream_args():
    request = Mock(match_info={"path": "c123"}, http_range=Mock(start=None, stop=None))
    response = web.StreamResponse()
    response.write_eof = AsyncMock()
    return request, response


def _assert_not_completed_cleanly(close_mock, request, response):
    """The connection is force-closed and the response is never finished for the client."""
    close_mock.assert_called_once_with(request.transport._sock)
    response.write_eof.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_pull_through_digest_failure_new_content_artifact(digest_failure_downloader):
    """A failed digest on a first-time pull-through raises the checksum error, not IntegrityError."""
    remote = await create_remote()
    ca = ContentArtifact(relative_path="c123")
    ra = RemoteArtifact(remote=remote, url="https://123/c123", content_artifact=ca, sha256="bad")
    request, response = _failing_stream_args()

    try:
        with pytest.raises(RuntimeError, match="failed checksum validation"):
            await Handler()._stream_remote_artifact(request, response, ra, save_artifact=True)
        _assert_not_completed_cleanly(digest_failure_downloader, request, response)
        assert ra.failed_at is None
        assert not await RemoteArtifact.objects.filter(url="https://123/c123").aexists()
    finally:
        await remote.adelete()


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_pull_through_digest_failure_existing_content_artifact(digest_failure_downloader):
    """A failed digest on an existing ContentArtifact still records failed_at."""
    content = await create_content()
    ca = await create_content_artifact(content)
    remote = await create_remote()
    ra = await RemoteArtifact.objects.acreate(
        remote=remote, url="https://123/c123", content_artifact=ca, sha256="bad"
    )
    request, response = _failing_stream_args()

    try:
        with pytest.raises(RuntimeError, match="failed checksum validation"):
            await Handler()._stream_remote_artifact(request, response, ra, save_artifact=True)
        _assert_not_completed_cleanly(digest_failure_downloader, request, response)
        await ra.arefresh_from_db()
        assert ra.failed_at is not None
    finally:
        await content.adelete()
        await remote.adelete()
