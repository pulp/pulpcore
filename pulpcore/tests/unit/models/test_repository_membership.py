from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction

from pulpcore.exceptions import ResourceImmutableError
from pulpcore.plugin.models import (
    Content,
    ContentArtifact,
    Repository,
    RepositoryContent,
    RepositoryMembership,
)


@pytest.fixture
def repository(db):
    repository = Repository.objects.create(name=uuid4(), versioned=False)
    repository.CONTENT_TYPES = [Content]
    return repository


@pytest.fixture
def hooks(repository):
    """Replace the repository hooks with mocks that record the order they are called in."""
    calls = []
    for name in ("initialize_new_version", "finalize_new_version", "on_new_version"):
        setattr(repository, name, Mock(side_effect=lambda v, name=name: calls.append(name)))
    repository.invalidate_cache = Mock(side_effect=lambda: calls.append("invalidate_cache"))
    return calls


@pytest.fixture
def content_pks(db):
    contents = [Content(pulp_type="core.content") for _ in range(0, 4)]
    Content.objects.bulk_create(contents)
    return [content.pk for content in contents]


def _add_rows(repository, pks):
    RepositoryContent.objects.bulk_create(
        [RepositoryContent(repository=repository, content_id=pk) for pk in pks]
    )


def _pks(qs):
    return set(qs.values_list("pk", flat=True))


def _qs(*pks):
    return Content.objects.filter(pk__in=pks)


def _rows(repository):
    # Tombstones of removed content are left out
    return set(
        RepositoryContent.objects.filter(
            repository=repository, removed_seq__isnull=True
        ).values_list("content_id", flat=True)
    )


def test_versioned_cannot_change(repository):
    """Verify that `versioned` cannot be changed after creation."""
    repository.versioned = True
    with pytest.raises(ValueError):
        repository.save()


def test_new_and_latest_version_return_memberships(repository):
    """
    Verify that `new_version()` returns a writable membership, `latest_version()` a read-only one,
    and that no version is created.
    """
    version = repository.new_version()
    assert isinstance(version, RepositoryMembership)
    assert version.complete is False

    latest = repository.latest_version()
    assert isinstance(latest, RepositoryMembership)
    assert latest.complete is True
    assert repository.versions.count() == 0


def test_new_version_rejects_base_version(repository):
    """Verify that `base_version` is rejected, since there are no versions to use as a base."""
    versioned = Repository.objects.create(name=uuid4())
    with pytest.raises(ValueError):
        repository.new_version(base_version=versioned.latest_version())


@pytest.mark.asyncio
@pytest.mark.django_db
async def test_alatest_version_returns_read_only_membership():
    """Verify that `alatest_version()` returns a read-only membership."""
    repository = await Repository.objects.acreate(name=uuid4(), versioned=False)
    try:
        version = await repository.alatest_version()
        assert isinstance(version, RepositoryMembership)
        assert version.complete is True
    finally:
        await repository.adelete()


def test_unversioned_membership_is_unique(repository, content_pks):
    """Verify that the same content cannot be in one unversioned repository twice."""
    _add_rows(repository, content_pks[:1])
    with pytest.raises(IntegrityError), transaction.atomic():
        _add_rows(repository, content_pks[:1])


def test_reads(repository, content_pks):
    """
    Verify that `content`, `get_content()` and `contains()` only see the content of this
    repository.
    """
    other = Repository.objects.create(name=uuid4(), versioned=False)
    _add_rows(repository, content_pks[:2])
    _add_rows(other, content_pks[2:])
    version = repository.latest_version()

    assert _pks(version.content) == set(content_pks[:2])
    assert _pks(version.get_content(_qs(*content_pks[1:]))) == {content_pks[1]}
    assert version.contains(Content.objects.get(pk=content_pks[0]))
    assert not version.contains(Content.objects.get(pk=content_pks[2]))


def test_previous_is_state_before_changes(repository, content_pks):
    """Verify that `previous()` hides the additions and brings back the removals."""
    # Before: 0, 1. The operation added 2 and removed 1, so the rows are now 0, 2.
    _add_rows(repository, [content_pks[0], content_pks[2]])
    version = repository.new_version()
    version._added = {content_pks[2]}
    version._removed = {content_pks[1]}

    assert _pks(version.content) == {content_pks[0], content_pks[2]}
    assert _pks(version.previous().content) == {content_pks[0], content_pks[1]}


def test_writes_are_checked_before_writing(repository, content_pks):
    """
    Verify that read-only instances, wrong querysets and unsupported content types are rejected
    before anything is written.
    """
    read_only = repository.latest_version()
    with pytest.raises(ResourceImmutableError):
        read_only.add_content(_qs(content_pks[0]))
    with pytest.raises(ResourceImmutableError):
        read_only.remove_content(_qs(content_pks[0]))
    with pytest.raises(RuntimeError):
        with read_only:
            pass

    version = repository.new_version()
    with pytest.raises(AssertionError):
        version.add_content(Repository.objects.all())
    wrong_type = Content.objects.create(pulp_type="wrong.type")
    with pytest.raises(ValueError):
        version.add_content(_qs(wrong_type.pk))

    assert _rows(repository) == set()


def test_add_and_remove_content(repository, content_pks):
    """
    Verify that only new content is added and reported, and that absent content is ignored on
    removal.
    """
    _add_rows(repository, content_pks[:1])
    version = repository.new_version()

    version.add_content(_qs(*content_pks[:2]))
    assert _pks(version.added()) == {content_pks[1]}
    assert _rows(repository) == set(content_pks[:2])
    assert not RepositoryContent.objects.filter(
        repository=repository, version_added__isnull=False
    ).exists()

    version.remove_content(_qs(content_pks[0], content_pks[3]))
    assert _pks(version.removed()) == {content_pks[0]}
    assert _rows(repository) == {content_pks[1]}


def test_add_and_remove_in_one_operation(repository, content_pks):
    """
    Verify that adding then removing content, or removing then adding it, counts as no change.
    """
    _add_rows(repository, content_pks[:1])
    version = repository.new_version()

    version.add_content(_qs(content_pks[1]))
    version.remove_content(_qs(content_pks[1]))
    version.remove_content(_qs(content_pks[0]))
    version.add_content(_qs(content_pks[0]))

    assert _pks(version.added()) == set()
    assert _pks(version.removed()) == set()
    assert _rows(repository) == {content_pks[0]}


def test_add_content_processes_input_in_bounded_batches(repository, monkeypatch):
    """Verify that `add_content()` writes in batches of `RepositoryMembership.BATCH_SIZE`."""
    monkeypatch.setattr(RepositoryMembership, "BATCH_SIZE", 2)
    contents = [Content(pulp_type="core.content") for _ in range(0, 5)]
    Content.objects.bulk_create(contents)
    pks = [content.pk for content in contents]

    original_bulk_create = RepositoryContent.objects.bulk_create
    batch_sizes = []

    def recording_bulk_create(objs, *args, **kwargs):
        objs = list(objs)
        batch_sizes.append(len(objs))
        return original_bulk_create(objs, *args, **kwargs)

    monkeypatch.setattr(RepositoryContent.objects, "bulk_create", recording_bulk_create)

    version = repository.new_version()
    version.add_content(_qs(*pks))

    # Every unit landed and is reported as added, and no single insert exceeded the batch size.
    assert _rows(repository) == set(pks)
    assert _pks(version.added()) == set(pks)
    assert batch_sizes == [2, 2, 1]


def test_set_content(repository, content_pks):
    """Verify that `set_content()` removes the extra content and adds the missing content."""
    _add_rows(repository, content_pks[:2])
    version = repository.new_version()
    version.set_content(_qs(*content_pks[1:3]))

    assert _rows(repository) == set(content_pks[1:3])
    assert _pks(version.added()) == {content_pks[2]}
    assert _pks(version.removed()) == {content_pks[0]}


def test_exit_with_changes(repository, content_pks, hooks):
    """
    Verify the order of the hooks and the cache invalidation when the operation changed content.
    """
    with repository.new_version() as version:
        version.add_content(_qs(content_pks[0]))

    assert hooks == [
        "initialize_new_version",
        "finalize_new_version",
        "on_new_version",
        "invalidate_cache",
    ]
    assert version.complete is True


def test_exit_without_changes(repository, content_pks, hooks):
    """
    Verify that `on_new_version()` and the cache invalidation are skipped when nothing changed.
    """
    _add_rows(repository, content_pks[:1])
    with repository.new_version() as version:
        version.add_content(_qs(content_pks[0]))

    assert hooks == ["initialize_new_version", "finalize_new_version"]
    assert version.complete is True


@pytest.mark.parametrize("failing", ("finalize", "block"))
def test_failure_keeps_changes(repository, content_pks, hooks, failing):
    """
    Verify that a failure keeps the written rows, invalidates the cache and skips
    `on_new_version()`.
    """
    if failing == "finalize":
        repository.finalize_new_version.side_effect = RuntimeError
    with pytest.raises(RuntimeError):
        with repository.new_version() as version:
            version.add_content(_qs(content_pks[0]))
            if failing == "block":
                raise RuntimeError

    repository.on_new_version.assert_not_called()
    repository.invalidate_cache.assert_called_once()
    assert _rows(repository) == {content_pks[0]}
    assert version.complete is True


def test_pull_through_adds_content_without_a_task(repository, monkeypatch):
    """Pull-through adds content to an unversioned repository directly, without dispatching."""
    dispatch = Mock()
    monkeypatch.setattr("pulpcore.plugin.tasking.dispatch", dispatch)
    content = Content.objects.create(pulp_type="core.content")
    ca = ContentArtifact.objects.create(content=content, relative_path="a.txt")

    assert repository.pull_through_add_content(ca) is None
    assert _rows(repository) == {content.pk}

    # Content already in the repository is not added again
    assert repository.pull_through_add_content(ca) is None
    assert RepositoryContent.objects.filter(repository=repository).count() == 1
    dispatch.assert_not_called()


def test_remove_keeps_tombstone(repository, content_pks):
    """
    Verify that removed content stays as a tombstone row with a sequence number, and that adding it
    again creates a new row.
    """
    assert repository.latest_version().seq == 0
    version = repository.new_version()
    version.add_content(_qs(content_pks[0]))
    version.remove_content(_qs(content_pks[0]))

    tombstone = RepositoryContent.objects.get(repository=repository, content_id=content_pks[0])
    assert tombstone.removed_seq > tombstone.added_seq
    assert repository.latest_version().seq == tombstone.removed_seq
    assert not repository.latest_version().contains(Content.objects.get(pk=content_pks[0]))

    version.add_content(_qs(content_pks[0]))
    assert RepositoryContent.objects.filter(content_id=content_pks[0]).count() == 2
    assert _rows(repository) == {content_pks[0]}


def test_changes_since(repository, content_pks):
    """
    Verify that `changes_since()` compares the content at a sequence number with the content now,
    so content removed and added again in between is not reported.
    """
    a, b, c = content_pks[:3]
    version = repository.new_version()
    seqs = []
    for write, pk in (
        (version.add_content, a),
        (version.add_content, b),
        (version.remove_content, a),
        (version.add_content, c),
        (version.add_content, a),
    ):
        write(_qs(pk))
        seqs.append(repository.latest_version().seq)
    latest = repository.latest_version()

    # At the second change the repository held a and b, now it holds b, c and a
    added, removed = latest.changes_since(seqs[1])
    assert (_pks(added), _pks(removed)) == ({c}, set())
    # At the third change it held only b
    added, removed = latest.changes_since(seqs[2])
    assert (_pks(added), _pks(removed)) == ({a, c}, set())
    # Before the first change it held nothing
    added, removed = latest.changes_since(0)
    assert (_pks(added), _pks(removed)) == ({a, b, c}, set())

    version.remove_content(_qs(b))
    added, removed = repository.latest_version().changes_since(seqs[4])
    assert (_pks(added), _pks(removed)) == (set(), {b})


def test_membership_at_seq(repository, content_pks):
    """
    Verify that a membership created with a sequence number holds the content as it was after that
    change and is read-only.
    """
    a, b, c = content_pks[:3]
    version = repository.new_version()
    version.add_content(_qs(a, b))
    seq = repository.latest_version().seq
    version.add_content(_qs(c))
    version.remove_content(_qs(a))

    pinned = RepositoryMembership(repository, seq=seq)
    assert _pks(pinned.content) == {a, b}
    assert pinned.seq == seq
    with pytest.raises(ResourceImmutableError):
        pinned.add_content(_qs(c))
