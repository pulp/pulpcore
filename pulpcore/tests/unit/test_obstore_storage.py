"""Exercise Pulp's optional django-obstore storage integration."""

from hashlib import sha256

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile

from pulpcore.app.models import Domain
from pulpcore.app.serializers.domain import AmazonS3SettingsSerializer, AzureSettingsSerializer
from pulpcore.app.storage_backends import (
    DOMAIN_STORAGE_BACKENDS,
    OBSTORE_BACKENDS,
    backend_path,
    legacy_backend_path,
    open_stream,
)
from pulpcore.plugin.util import get_direct_storage_url


def test_obstore_selection_preserves_domain_identifiers(settings):
    """Selecting obstore for S3 keeps the Domain identifier and Azure's implementation."""
    settings.DOMAIN_STORAGE_OBSTORE_BACKENDS = ["s3"]
    assert backend_path("storages.backends.s3boto3.S3Boto3Storage") == OBSTORE_BACKENDS["s3"]
    assert backend_path("azure") == DOMAIN_STORAGE_BACKENDS["azure"]
    assert legacy_backend_path(OBSTORE_BACKENDS["s3"]) == "storages.backends.s3.S3Storage"


@pytest.mark.parametrize(
    ("kind", "serializer_class", "options"),
    [
        (
            "s3",
            AmazonS3SettingsSerializer,
            {
                "bucket_name": "pulp-artifacts",
                "access_key": "example",
                "secret_key": "example",
                "region_name": "us-east-1",
            },
        ),
        (
            "azure",
            AzureSettingsSerializer,
            {
                "azure_container": "pulp-artifacts",
                "account_name": "example",
                "account_key": "ZXhhbXBsZQ==",
                "expiration_secs": 300,
            },
        ),
    ],
)
def test_obstore_domain_reads_and_writes(kind, serializer_class, options, monkeypatch, settings):
    """Persisted provider settings construct a storage that keeps artifact names and ranges."""
    pytest.importorskip("obstore")
    pytest.importorskip("botocore" if kind == "s3" else "azure.storage.blob")
    from obstore.store import MemoryStore

    from pulpcore.app.storage_backends import backend_class

    settings.DOMAIN_STORAGE_OBSTORE_BACKENDS = ["s3", "azure"]
    store = MemoryStore()
    monkeypatch.setattr(backend_class(kind), "_make_store", lambda self: store)
    serializer = serializer_class(data={**options, "location": "existing-prefix"})
    serializer.is_valid(raise_exception=True)
    domain = Domain(
        name="tenant",
        storage_class=legacy_backend_path(kind),
        storage_settings=serializer.validated_data,
    )
    storage = domain.get_storage()
    assert storage.save("artifact/example", ContentFile(b"old")) == "artifact/example"
    name = storage.save("artifact/example", ContentFile(b"0123456789"))
    assert name == "artifact/example"
    assert bytes(store.get("existing-prefix/artifact/example").bytes()) == b"0123456789"
    with open_stream(storage, name, start=2, length=4) as stream:
        assert stream.read(100) == b"2345"
        assert stream.read() == b""
    file = ContentFile(b"", name=name)
    url = get_direct_storage_url(
        file, headers={"Content-Disposition": "attachment;filename=artifact"}, domain=domain
    )
    assert "existing-prefix/artifact/example" in url
    assert "attachment" in url

    payload = b"immutable artifact"
    digest = sha256(payload).hexdigest()
    key = f"artifact/{domain.pulp_id}/{digest[:2]}/{digest[2:]}"
    with pytest.raises(ValueError, match="does not match"):
        storage.save(key, ContentFile(b"wrong bytes"))
    assert storage.save(key, ContentFile(payload)) == key
    assert storage.save(key, ContentFile(b"wrong bytes")) == key
    assert bytes(store.get(f"existing-prefix/{key}").bytes()) == payload
    with pytest.raises(NotImplementedError, match="Use save"):
        storage.open(key, "wb")


def test_obstore_rejects_incompatible_options(settings):
    """An unsupported upload policy fails instead of silently changing object metadata."""
    pytest.importorskip("obstore")
    settings.DOMAIN_STORAGE_OBSTORE_BACKENDS = ["s3"]
    with pytest.raises(ImproperlyConfigured, match="object_parameters"):
        AmazonS3SettingsSerializer().create(
            {"bucket_name": "pulp", "object_parameters": {"ServerSideEncryption": "aws:kms"}}
        )
