"""Resolve Pulp Domain storage identifiers and adapt storage operations.

Domain records retain historical class paths for API and rolling-upgrade compatibility. This
module maps those paths and supported aliases to stable backend IDs, selects implementations for
non-default Domains, and serializes IDs back to legacy paths. The default Domain uses Django's
`STORAGES["default"]`. The mapping replaces implementations of existing storage types; it does not
register new types.

Artifact-delivery helpers:

- `signed_url()` adapts generic response headers and methods to the selected provider.
- `get_direct_storage_url()` requests a direct provider URL when the Domain supports it.
- `get_artifact_url()` returns a usable URL, falling back to Pulp's content app when needed.
- `open_stream()` provides bounded reads when Pulp serves stored content itself.
"""

from contextlib import contextmanager
from types import SimpleNamespace

from django.utils.module_loading import import_string

from pulpcore.constants import STORAGE_BACKENDS, STORAGE_RESPONSE_MAP

# Class paths historically stored on Domain rows or accepted by the API.
LEGACY_STORAGE_CLASSES = SimpleNamespace(
    FILESYSTEM="pulpcore.app.models.storage.FileSystem",
    S3BOTO3="storages.backends.s3boto3.S3Boto3Storage",
    S3="storages.backends.s3.S3Storage",
    AZURE="storages.backends.azure_storage.AzureStorage",
    GCS="storages.backends.gcloud.GoogleCloudStorage",
)

# Vendored import paths retained as aliases, though they are not the canonical implementation paths.
VENDORED_STORAGE_ALIASES = SimpleNamespace(
    S3BOTO3="pulpcore.vendor.storages.backends.s3boto3.S3Boto3Storage",
)

# Translate historical class paths to stable backend IDs for internal dispatch.
LEGACY_BACKENDS = {
    LEGACY_STORAGE_CLASSES.FILESYSTEM: STORAGE_BACKENDS.FILESYSTEM,
    LEGACY_STORAGE_CLASSES.S3BOTO3: STORAGE_BACKENDS.S3,
    LEGACY_STORAGE_CLASSES.S3: STORAGE_BACKENDS.S3,
    LEGACY_STORAGE_CLASSES.AZURE: STORAGE_BACKENDS.AZURE,
    LEGACY_STORAGE_CLASSES.GCS: STORAGE_BACKENDS.GCS,
}

# Resolve those import aliases to their stable storage service IDs.
VENDORED_BACKEND_ALIASES = {VENDORED_STORAGE_ALIASES.S3BOTO3: STORAGE_BACKENDS.S3}

# Keep new or stable backend IDs serialized as historical class paths so older Pulp processes can
# still read Domain rows during a rolling upgrade.
LEGACY_BACKEND_PATHS = {
    STORAGE_BACKENDS.FILESYSTEM: LEGACY_STORAGE_CLASSES.FILESYSTEM,
    STORAGE_BACKENDS.S3: LEGACY_STORAGE_CLASSES.S3,
    STORAGE_BACKENDS.AZURE: LEGACY_STORAGE_CLASSES.AZURE,
    STORAGE_BACKENDS.GCS: LEGACY_STORAGE_CLASSES.GCS,
}

# Internal mapping from stable Domain storage IDs to Django storage implementations. Changing an
# implementation here changes which implementation is used for that backend.
DOMAIN_STORAGE_BACKENDS = {
    STORAGE_BACKENDS.FILESYSTEM: "pulpcore.app.models.storage.FileSystem",
    STORAGE_BACKENDS.S3: "pulpcore.vendor.storages.backends.s3.S3Storage",
    STORAGE_BACKENDS.AZURE: ("pulpcore.vendor.storages.backends.azure_storage.AzureStorage"),
    STORAGE_BACKENDS.GCS: "pulpcore.vendor.storages.backends.gcloud.GoogleCloudStorage",
}

# Recognize these paths even when the default Domain alone uses django-obstore.
OBSTORE_BACKENDS = {
    STORAGE_BACKENDS.S3: "pulpcore.app.obstore_storage.S3Storage",
    STORAGE_BACKENDS.AZURE: "pulpcore.app.obstore_storage.AzureStorage",
    STORAGE_BACKENDS.GCS: "pulpcore.app.obstore_storage.GCSStorage",
}

# Stable backend IDs recognized by Pulp's storage helpers.
BACKEND_IDS = frozenset(vars(STORAGE_BACKENDS).values())

# Generic response headers that Pulp can translate to provider-specific URL parameters.
URL_RESPONSE_HEADERS = frozenset().union(*(mapping for mapping in STORAGE_RESPONSE_MAP.values()))


def backend_id(value):
    """Return a stable ID for a built-in or mapped implementation path.

    Unknown paths return `None`; they are not treated as importable Domain
    backends merely because they happen to be present on `sys.path`.
    """
    if not isinstance(value, str):
        return None
    if value in BACKEND_IDS:
        return value
    if value in LEGACY_BACKENDS:
        return LEGACY_BACKENDS[value]
    if value in VENDORED_BACKEND_ALIASES:
        return VENDORED_BACKEND_ALIASES[value]
    for implementations in (DOMAIN_STORAGE_BACKENDS, OBSTORE_BACKENDS):
        for kind, path in implementations.items():
            if value == path and kind in BACKEND_IDS:
                return kind
    return None


def default_backend_id():
    """Identify the default Django storage without relying on its class path.

    Unrecognized custom default storages retain their path for compatibility,
    but cannot use Pulp's provider-specific redirect behavior.
    """
    from django.conf import settings

    path = settings.STORAGES["default"]["BACKEND"]
    return backend_id(path) or path


def legacy_backend_path(value):
    """Return a class-path identifier understood by older Pulp processes.

    Existing legacy paths, including the deprecated S3 alias, are preserved.
    Stable IDs and mapped implementation paths use a canonical legacy path.
    """
    if not isinstance(value, str):
        return value
    if value in LEGACY_BACKENDS:
        return value
    kind = backend_id(value)
    return LEGACY_BACKEND_PATHS.get(kind, value)


def backend_path(kind):
    """Return the internally selected class path for a stable backend ID."""
    # Pytest loads this module before DjangoDynaconf installs its settings object.
    from django.conf import settings

    kind = backend_id(kind)
    if kind is None:
        raise ValueError("Unknown storage backend")
    if kind in settings.DOMAIN_STORAGE_OBSTORE_BACKENDS:
        return OBSTORE_BACKENDS[kind]
    return DOMAIN_STORAGE_BACKENDS[kind]


def backend_class(kind):
    """Import the implementation selected for a built-in storage backend ID."""
    return import_string(backend_path(kind))


def signed_url(storage, kind, name, headers=None, method=None):
    """Create a storage URL from Pulp's provider-neutral headers and HTTP method.

    Only non-empty response headers recognized by a supported provider are used;
    each backend receives only the headers it supports. Replacement backends can
    implement `pulp_url` to translate these headers and the method themselves.
    Otherwise, this adapts the request to django-storages URL parameters; only
    its S3 backend accepts `method` as `http_method`. Raise `NotImplementedError`
    when the selected backend has no supported URL-signing behavior.
    """
    response_headers = {
        header: value
        for header, value in (headers or {}).items()
        if header in URL_RESPONSE_HEADERS and value is not None
    }
    if callable(pulp_url := getattr(storage, "pulp_url", None)):
        return pulp_url(name, headers=response_headers, method=method)

    kind = backend_id(kind)
    if kind not in STORAGE_RESPONSE_MAP:
        raise NotImplementedError(f"Storage backend {kind!r} does not support redirects.")
    parameters = {
        provider_header: value
        for header, provider_header in STORAGE_RESPONSE_MAP[kind].items()
        if (value := response_headers.get(header)) is not None
    }
    if kind == STORAGE_BACKENDS.S3:
        return storage.url(name, parameters=parameters, http_method=method)
    return storage.url(name, parameters=parameters)


class _BoundedReader:
    """Keep reads from a storage stream within the requested byte range.

    Clamp each read to the remaining range length so a caller's unbounded or
    oversized `read()` cannot return bytes past the range end. The underlying
    stream must already be positioned at the requested start offset.
    """

    def __init__(self, file, length):
        self.file = file
        self.remaining = length

    def read(self, size=-1):
        """Read at most `size` bytes, never beyond the selected range."""
        if self.remaining is not None:
            size = self.remaining if size is None or size < 0 else min(size, self.remaining)
        data = self.file.read(size)
        if self.remaining is not None:
            self.remaining -= len(data)
        return data


@contextmanager
def open_stream(storage, name, start=0, length=None):
    """Open the bounded stream used when Pulp serves an artifact itself.

    ArtifactResponse calls this for artifact distributions and for content
    responses that Pulp serves instead of redirecting to object storage. Use a
    backend's native ranged stream when available; otherwise seek on Django's
    `open()` result and bound returned bytes. The fallback may buffer the full
    object, depending on the backend. The stream is closed on context exit,
    including after errors or early termination.
    """
    if start < 0 or (length is not None and length < 0):
        raise ValueError("Stream start and length must be non-negative")
    if callable(native := getattr(storage, "open_stream", None)):
        with native(name, start=start, length=length) as stream:
            yield _BoundedReader(stream, length)
    else:
        with storage.open(name, "rb") as file:
            file.seek(start)
            yield _BoundedReader(file, length)
