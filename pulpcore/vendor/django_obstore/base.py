"""Shared Django Storage behavior for obstore-backed services."""

from __future__ import annotations

import io
import mimetypes
import posixpath
import tempfile
from datetime import UTC, timedelta
from pathlib import PurePosixPath

import obstore
from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.core.files import File
from django.core.files.storage import Storage
from django.core.files.utils import validate_file_name
from obstore.exceptions import AlreadyExistsError, NotFoundError

from .stream import aopen_stream, open_stream


def _name(value: str, *, directory: bool = False) -> str:
    """Normalize a logical key without allowing absolute or parent paths."""
    if not isinstance(value, str):
        raise TypeError("object name must be a string")
    value = value.replace("\\", "/")
    if "\x00" in value or value.startswith("/") or any(part == ".." for part in value.split("/")):
        raise SuspiciousFileOperation(f"unsafe object name: {value!r}")
    # obstore #429 can fail a whole listing on an externally written `//` key.
    # Normalize our writes; retain this policy even after upstream fixes legacy reads.
    clean = posixpath.normpath(value)
    if clean == ".":
        clean = ""
    if not directory and not clean:
        raise SuspiciousFileOperation("object name cannot be empty")
    return clean


class _BinaryReader:
    """Adapt obstore's byte-buffer reader to Django's binary file API."""

    def __init__(self, reader):
        """Wrap an obstore readable file."""
        self._reader = reader
        self.closed = False

    def read(self, size=-1):
        """Return regular `bytes`, including for a read to EOF."""
        return bytes(self._reader.read(None if size is None or size < 0 else size))

    def seek(self, offset, whence=io.SEEK_SET):
        """Seek within the object."""
        return self._reader.seek(offset, whence)

    def tell(self):
        """Return the current read offset."""
        return self._reader.tell()

    def close(self):
        """Close the reader once."""
        if not self.closed:
            self._reader.close()
            self.closed = True

    def readable(self):
        """Report that the file is readable."""
        return True

    def seekable(self):
        """Report that the file supports seeking."""
        return True


class _BinaryWriter:
    """Adapt obstore's multipart writer to Django's binary file API."""

    def __init__(self, writer):
        """Wrap an obstore writable file."""
        self._writer = writer
        self.closed = False

    def write(self, data):
        """Write a binary chunk."""
        return self._writer.write(data)

    def flush(self):
        """Flush pending bytes to obstore."""
        return self._writer.flush()

    def close(self):
        """Finalize the object once."""
        if not self.closed:
            self._writer.close()
            self.closed = True

    def writable(self):
        """Report that the file is writable."""
        return True


class BaseObstoreStorage(Storage):
    """Implement Django's storage contract with a provider-supplied obstore store.

    `prefix` is a logical namespace within the bucket or container; callers
    continue to use names relative to it. `config`, `client_options`,
    `retry_config`, and `credential_provider` are passed to obstore. When no
    credentials are specified, obstore's native provider chain is used.
    """

    def __init__(
        self,
        *,
        prefix: str = "",
        config: dict | None = None,
        client_options: dict | None = None,
        retry_config: dict | None = None,
        credential_provider=None,
        file_overwrite: bool = True,
        default_attributes: dict | None = None,
        default_tags: dict[str, str] | None = None,
        stream_chunk_size: int = 256 * 1024,
        store=None,
    ):
        """Configure the shared store, upload behavior, and stream chunk size."""
        self.prefix = _name(prefix, directory=True)
        self.config = dict(config or {})
        self.client_options = dict(client_options or {})
        self.retry_config = retry_config
        self.credential_provider = credential_provider
        self.file_overwrite = file_overwrite
        self.default_attributes = dict(default_attributes or {})
        self.default_tags = dict(default_tags or {})
        if stream_chunk_size <= 0:
            raise ValueError("stream_chunk_size must be positive")
        self.stream_chunk_size = stream_chunk_size
        self.store = store if store is not None else self._make_store()

    def _make_store(self):
        """Construct the provider's obstore store."""
        raise NotImplementedError

    def _store_options(self) -> dict:
        """Return common obstore constructor options."""
        return {
            "config": self.config or None,
            "client_options": self.client_options or None,
            "retry_config": self.retry_config,
            "credential_provider": self.credential_provider,
        }

    def _key(self, name: str, *, directory: bool = False) -> str:
        """Map a logical name to its physical object key."""
        name = _name(name, directory=directory)
        # Use the same physical key for obstore operations and provider SDK signers.
        return "/".join(part for part in (self.prefix, name) if part)

    def __eq__(self, other):
        """Compare construction options for stable Django migration detection."""
        if type(self) is not type(other):
            return NotImplemented
        if not hasattr(self, "deconstruct"):
            return self is other
        return self.deconstruct()[1:] == other.deconstruct()[1:]

    def get_object_options(self, name: str, content) -> tuple[dict, dict[str, str]]:
        """Return obstore attributes and tags for an upload.

        Subclasses can override this hook to inspect the logical `name` or
        Django `content`; the default returns copies of configured mappings.
        """
        attributes = self.default_attributes.copy()
        if not any(key.lower() == "content-type" for key in attributes):
            content_type = getattr(content, "content_type", None)
            attributes["Content-Type"] = (
                content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
            )
        return attributes, self.default_tags.copy()

    @staticmethod
    def _content_chunks(content):
        """Yield bytes from Django chunks, including text-mode ContentFile data."""
        encoding = settings.DEFAULT_CHARSET if settings.configured else "utf-8"
        for chunk in content.chunks():
            yield chunk.encode(encoding) if isinstance(chunk, str) else bytes(chunk)

    def save(self, name, content, max_length=None):
        """Save content and retain `max_length` for conditional-PUT race retries."""
        if name is None:
            name = content.name
        if not hasattr(content, "chunks"):
            content = File(content, name)
        validate_file_name(name, allow_relative_path=True)
        name = self.get_available_name(name, max_length=max_length)
        validate_file_name(name, allow_relative_path=True)
        name = self._save(name, content, max_length=max_length)
        validate_file_name(name, allow_relative_path=True)
        return name

    def _open(self, name, mode="rb"):
        """Open a seekable binary reader or multipart binary writer."""
        key = self._key(name)
        if mode == "rb":
            try:
                file = _BinaryReader(obstore.open_reader(self.store, key))
            except (NotFoundError, FileNotFoundError) as exc:
                raise FileNotFoundError(name) from exc
        elif mode == "wb":
            if not self.file_overwrite:
                raise NotImplementedError(
                    "open(..., 'wb') cannot enforce create-only semantics; use save()"
                )
            attributes, tags = self.get_object_options(name, None)
            file = _BinaryWriter(
                obstore.open_writer(
                    self.store, key, attributes=attributes or None, tags=tags or None
                )
            )
        else:
            raise ValueError("only rb and wb modes are supported")
        return File(file, name)

    def _save(self, name, content, *, max_length=None):
        """Upload file-like input or Django chunks; retry create conflicts."""
        name = _name(name)
        attributes, tags = self.get_object_options(name, content)
        options = {"attributes": attributes or None, "tags": tags or None}
        if self.file_overwrite:
            source = None
            if callable(getattr(content, "read", None)) and callable(
                getattr(content, "seek", None)
            ):
                try:
                    content.seek(0)
                    if isinstance(content.read(0), bytes):
                        source = content
                except (AttributeError, OSError):
                    pass
            if source is None:
                source = self._content_chunks(content)
            self.store.put(self._key(name), source, **options)
            return name

        # A replayable disk spool makes create-only retries safe for non-seekable uploads.
        with tempfile.TemporaryFile() as spool:
            for chunk in self._content_chunks(content):
                spool.write(chunk)
            while True:
                spool.seek(0)
                try:
                    self.store.put(self._key(name), spool, mode="create", **options)
                    return name
                except AlreadyExistsError:
                    name = self.get_available_name(
                        self.get_alternative_name_for(name), max_length=max_length
                    )

    def get_alternative_name_for(self, name: str) -> str:
        """Generate a sibling name after an atomic create conflict."""
        directory, filename = posixpath.split(name)
        extension = "".join(PurePosixPath(filename).suffixes)
        root = filename.removesuffix(extension)
        return posixpath.join(directory, self.get_alternative_name(root, extension))

    def is_name_available(self, name, max_length=None):
        """Keep the original key for overwrite uploads and still enforce max_length."""
        if self.file_overwrite:
            return max_length is None or len(name) <= max_length
        return super().is_name_available(name, max_length=max_length)

    def get_available_name(self, name, max_length=None):
        """Ask Django for an available, safe logical filename."""
        return super().get_available_name(_name(name), max_length=max_length)

    def exists(self, name):
        """Return whether a single object exists."""
        try:
            self.store.head(self._key(name))
            return True
        except (NotFoundError, FileNotFoundError):
            return False

    def delete(self, name):
        """Delete an object; deleting an absent object is harmless."""
        if not name:
            return
        try:
            self.store.delete(self._key(name))
        except (NotFoundError, FileNotFoundError):
            pass

    def size(self, name):
        """Return object size in bytes, or raise `FileNotFoundError`."""
        try:
            return self.store.head(self._key(name))["size"]
        except (NotFoundError, FileNotFoundError) as exc:
            raise FileNotFoundError(name) from exc

    def get_modified_time(self, name):
        """Return the provider's last-modified time in Django's timezone mode."""
        try:
            modified = self.store.head(self._key(name))["last_modified"]
        except (NotFoundError, FileNotFoundError) as exc:
            raise FileNotFoundError(name) from exc
        use_tz = settings.USE_TZ if settings.configured else True
        if use_tz:
            return modified if modified.tzinfo else modified.replace(tzinfo=UTC)
        return modified.astimezone().replace(tzinfo=None) if modified.tzinfo else modified

    def listdir(self, path):
        """Return immediate directory and file names below a logical path."""
        key = self._key(path, directory=True)
        listing_prefix = f"{key}/" if key else ""
        result = self.store.list_with_delimiter(listing_prefix or None)
        directories = sorted(
            {entry[len(listing_prefix) :].rstrip("/") for entry in result["common_prefixes"]}
        )
        files = sorted(
            {
                entry["path"][len(listing_prefix) :]
                for entry in result["objects"]
                if entry["path"] != listing_prefix
            }
        )
        return directories, files

    def open_stream(self, name, start=0, length=None):
        """Open a synchronous half-open byte range as a context manager.

        `start` is a non-negative byte offset. `length=None` reads to EOF.
        Its `read(size)` method never returns more than the requested size.
        """
        return open_stream(
            self.store,
            self._key(name),
            start=start,
            length=length,
            chunk_size=self.stream_chunk_size,
        )

    def aopen_stream(self, name, start=0, length=None):
        """Open an asynchronous byte range as an async context manager.

        Use `await stream.aread(size)` inside the context. The stream releases
        its underlying GET result even if the caller exits early or raises.
        """
        return aopen_stream(
            self.store,
            self._key(name),
            start=start,
            length=length,
            chunk_size=self.stream_chunk_size,
        )

    def url(self, name, *, method="GET", expire=3600, response_headers=None):
        """Sign a URL for `method` for `expire` seconds.

        Supported HTTP response-header overrides depend on the provider.
        Unsupported headers raise `ValueError` instead of being ignored.
        """
        key = self._key(name)
        method = method.upper()
        if expire <= 0:
            raise ValueError("expire must be positive")
        if response_headers:
            if method not in ("GET", "HEAD"):
                raise ValueError("response header overrides require GET or HEAD")
            # obstore #746 cannot put response overrides into the signature.
            # Use provider SDKs until obstore exposes signed override parameters.
            return self._sign_with_headers(key, method, expire, response_headers)
        return obstore.sign(self.store, method, key, expires_in=timedelta(seconds=expire))

    def _sign_with_headers(self, key, method, expire, response_headers):
        """Sign provider-specific response overrides when available."""
        raise NotImplementedError("response header signing is unavailable for this backend")

    def path(self, name):
        """Raise because cloud objects have no local filesystem path."""
        raise NotImplementedError("object storage does not expose a local filesystem path")
