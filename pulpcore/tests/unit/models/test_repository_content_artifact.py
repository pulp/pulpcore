from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction

from pulpcore.app.models import ContentArtifact, RepositoryContent, RepositoryContentArtifact
from pulpcore.plugin.models import Content, Repository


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


def _live_log_row(repository, content):
    return RepositoryContent.objects.get(
        repository=repository, content=content, version_added__isnull=True
    )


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


def test_parent_dir_index_exists():
    """A (repository, parent_dir) index backs O(children) directory listing."""
    index_field_sets = [tuple(index.fields) for index in RepositoryContentArtifact._meta.indexes]
    assert ("repository", "parent_dir") in index_field_sets


def test_add_content_writes_one_leaf_row_per_path(repository):
    """Adding content writes a file (leaf) row per ContentArtifact relative path."""
    content = _content_at("a/b.txt")
    _add(repository, content)
    leaf = _leaf(repository, "a/b.txt")
    assert leaf.is_dir is False
    assert leaf.content_artifact.content_id == content.pk


def test_replace_path_tombstones_displaced_content(repository):
    """Replacing the content at a path tombstones the displaced content in the log."""
    first = _content_at("p")
    second = _content_at("p")
    _add(repository, first)
    _add(repository, second)

    assert _leaf(repository, "p").content_artifact.content_id == second.pk
    assert _live_log_row(repository, first).removed_seq is not None
    assert _live_log_row(repository, second).removed_seq is None


def test_replace_path_keeps_content_live_at_other_path(repository):
    """A content unit referenced at another live path is NOT tombstoned when one path is replaced."""
    multi = _content_at("p1", "p2")
    other = _content_at("p1")
    _add(repository, multi)
    _add(repository, other)

    # p1 now served by `other`, but `multi` is still live via p2 -> not tombstoned
    assert _leaf(repository, "p1").content_artifact.content_id == other.pk
    assert _leaf(repository, "p2").content_artifact.content_id == multi.pk
    assert _live_log_row(repository, multi).removed_seq is None
    assert _live_log_row(repository, other).removed_seq is None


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


def test_adding_file_creates_ancestor_dir_rows(repository):
    """Adding a/b/c.txt creates refcounted directory rows for a/ and a/b/."""
    _add(repository, _content_at("a/b/c.txt"))

    assert _dir(repository, "a/").child_count == 1
    assert _dir(repository, "a/").parent_dir == ""
    assert _dir(repository, "a/").child_name == "a/"
    assert _dir(repository, "a/b/").child_count == 1
    assert _dir(repository, "a/b/").parent_dir == "a/"
    assert _children(repository, "") == {("a/", True)}
    assert _children(repository, "a/") == {("b/", True)}
    assert _children(repository, "a/b/") == {("c.txt", False)}


def test_sibling_files_increment_directory_child_count(repository):
    """Two files in a directory give it child_count 2 and list both as children."""
    _add(repository, _content_at("a/b/c.txt"))
    _add(repository, _content_at("a/b/d.txt"))

    assert _dir(repository, "a/b/").child_count == 2
    assert _dir(repository, "a/").child_count == 1
    assert _children(repository, "a/b/") == {("c.txt", False), ("d.txt", False)}


def test_removing_last_child_collapses_dirs(repository):
    """Removing the only file under a/b/ deletes the a/ and a/b/ directory rows."""
    content = _content_at("a/b/c.txt")
    _add(repository, content)

    version = repository.new_version()
    version.remove_content(Content.objects.filter(pk=content.pk))

    assert not RepositoryContentArtifact.objects.filter(repository=repository).exists()


def test_removing_non_last_child_keeps_dir(repository):
    """Removing one of two files under a/b/ keeps the directory, decrementing its count."""
    first = _content_at("a/b/c.txt")
    second = _content_at("a/b/d.txt")
    _add(repository, first)
    _add(repository, second)

    version = repository.new_version()
    version.remove_content(Content.objects.filter(pk=first.pk))

    assert _dir(repository, "a/b/").child_count == 1
    assert _dir(repository, "a/").child_count == 1
    assert _children(repository, "a/b/") == {("d.txt", False)}


def test_file_at_root_has_no_directory_rows(repository):
    """A file at the repository root creates no directory rows."""
    _add(repository, _content_at("z.txt"))

    assert not RepositoryContentArtifact.objects.filter(repository=repository, is_dir=True).exists()
    assert _children(repository, "") == {("z.txt", False)}
