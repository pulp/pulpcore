from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction

from pulpcore.plugin.models import (
    Content,
    ContentArtifact,
    Repository,
    RepositoryContent,
    RepositoryContentArtifact,
)


@pytest.fixture
def repository(db):
    repository = Repository.objects.create(name=uuid4(), versioned=False)
    repository.CONTENT_TYPES = [Content]
    return repository


def _content_at(*relative_paths):
    """Create a content unit with a ContentArtifact (no artifact) at each relative path."""
    content = Content.objects.create(pulp_type="core.content")
    for relative_path in relative_paths:
        ContentArtifact.objects.create(content=content, relative_path=relative_path)
    return content


def _add(repository, *content):
    version = repository.new_version()
    version.add_content(Content.objects.filter(pk__in=[c.pk for c in content]))


def _is_member(repository, content):
    # Tombstones of removed content are left out
    return RepositoryContent.objects.filter(
        repository=repository, content=content, version_added__isnull=True, removed_seq__isnull=True
    ).exists()


def _leaf(repository, relative_path):
    return RepositoryContentArtifact.objects.get(
        repository=repository, relative_path=relative_path, is_dir=False
    )


def test_unique_path_per_repository(repository):
    """One live row per (domain, repository, relative_path): a duplicate is rejected."""
    RepositoryContentArtifact.objects.create(
        repository=repository,
        pulp_domain=repository.pulp_domain,
        relative_path="a/b.txt",
        parent_dir="a/",
        child_name="b.txt",
        is_dir=False,
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            RepositoryContentArtifact.objects.create(
                repository=repository,
                pulp_domain=repository.pulp_domain,
                relative_path="a/b.txt",
                parent_dir="a/",
                child_name="b.txt",
                is_dir=False,
            )


def test_replace_path_removes_displaced_content(repository):
    """Replacing the content at a path removes the displaced content from the repository."""
    first = _content_at("p")
    second = _content_at("p")
    _add(repository, first)
    _add(repository, second)

    assert _leaf(repository, "p").content_artifact.content_id == second.pk
    assert not _is_member(repository, first)
    assert _is_member(repository, second)
    # The displaced content is kept as a tombstone
    assert RepositoryContent.objects.get(
        repository=repository, content=first, removed_seq__isnull=False
    )


def test_add_same_path_twice_in_one_call_is_rejected(repository):
    """Content units with the same relative path in one add are rejected, and nothing is added."""
    first = _content_at("p")
    second = _content_at("p")

    with pytest.raises(ValueError):
        _add(repository, first, second)

    assert not _is_member(repository, first)
    assert not _is_member(repository, second)
    assert not RepositoryContentArtifact.objects.filter(repository=repository).exists()


def test_replace_path_keeps_content_live_at_other_path(repository):
    """A content unit referenced at another live path is NOT removed when one path is replaced."""
    multi = _content_at("p1", "p2")
    other = _content_at("p1")
    _add(repository, multi)
    _add(repository, other)

    # p1 now served by `other`, but `multi` is still live via p2 -> not removed
    assert _leaf(repository, "p1").content_artifact.content_id == other.pk
    assert _leaf(repository, "p2").content_artifact.content_id == multi.pk
    assert _is_member(repository, multi)
    assert _is_member(repository, other)


def _dir(repository, relative_path):
    return RepositoryContentArtifact.objects.get(
        repository=repository, relative_path=relative_path, is_dir=True
    )


def _children(repository, parent_dir):
    return set(
        RepositoryContentArtifact.objects.filter(
            repository=repository, parent_dir=parent_dir
        ).values_list("child_name", "is_dir")
    )


def test_adding_files_creates_and_counts_dir_rows(repository):
    """Adding a/b/c.txt creates rows for a/ and a/b/; a sibling file increments the a/b/ count."""
    _add(repository, _content_at("a/b/c.txt"))

    assert _dir(repository, "a/").child_count == 1
    assert _dir(repository, "a/").parent_dir == ""
    assert _dir(repository, "a/").child_name == "a/"
    assert _dir(repository, "a/b/").child_count == 1
    assert _dir(repository, "a/b/").parent_dir == "a/"
    assert _children(repository, "") == {("a/", True)}
    assert _children(repository, "a/") == {("b/", True)}
    assert _children(repository, "a/b/") == {("c.txt", False)}

    _add(repository, _content_at("a/b/d.txt"))

    assert _dir(repository, "a/b/").child_count == 2
    assert _dir(repository, "a/").child_count == 1
    assert _children(repository, "a/b/") == {("c.txt", False), ("d.txt", False)}


def test_removing_files_decrements_then_collapses_dirs(repository):
    """Removing one of two files under a/b/ keeps the dirs; removing the last one deletes them."""
    first = _content_at("a/b/c.txt")
    second = _content_at("a/b/d.txt")
    _add(repository, first)
    _add(repository, second)

    repository.new_version().remove_content(Content.objects.filter(pk=first.pk))

    assert _dir(repository, "a/b/").child_count == 1
    assert _dir(repository, "a/").child_count == 1
    assert _children(repository, "a/b/") == {("d.txt", False)}

    repository.new_version().remove_content(Content.objects.filter(pk=second.pk))

    assert not RepositoryContentArtifact.objects.filter(repository=repository).exists()


def test_file_at_root_has_no_directory_rows(repository):
    """A file at the repository root creates no directory rows."""
    _add(repository, _content_at("z.txt"))

    assert not RepositoryContentArtifact.objects.filter(repository=repository, is_dir=True).exists()
    assert _children(repository, "") == {("z.txt", False)}


def test_repository_delete_removes_path_rows(repository):
    """Deleting the repository removes its file and directory rows."""
    _add(repository, _content_at("a/b/c.txt"), _content_at("a/d.txt"))
    repository_pk = repository.pk

    repository.delete()

    assert not RepositoryContentArtifact.objects.filter(repository_id=repository_pk).exists()
