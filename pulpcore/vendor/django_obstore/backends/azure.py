"""Azure Blob Storage Django backend."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from django.utils.deconstruct import deconstructible
from obstore.store import AzureStore

from pulpcore.vendor.django_obstore.base import BaseObstoreStorage

_SAS_RESPONSE_PARAMETERS = {
    "content-disposition": "content_disposition",
    "content-type": "content_type",
    "content-language": "content_language",
    "content-encoding": "content_encoding",
    "cache-control": "cache_control",
}


@deconstructible
class AzureStorage(BaseObstoreStorage):
    """Store Django files in an Azure Blob Storage container.

    Azure response-header overrides require an account key for SAS signing;
    ordinary URLs use obstore's native credential handling.
    """

    def __init__(
        self,
        container_name: str,
        *,
        signing_account_name: str | None = None,
        signing_account_key: str | None = None,
        signing_endpoint: str | None = None,
        **kwargs,
    ):
        """Configure a container and optional account-key SAS signer."""
        if not container_name:
            raise ValueError("container_name is required")
        self.container_name = container_name
        self.signing_account_name = signing_account_name
        self.signing_account_key = signing_account_key
        self.signing_endpoint = signing_endpoint
        super().__init__(**kwargs)

    def _make_store(self):
        """Build an obstore Azure Blob store."""
        return AzureStore(self.container_name, **self._store_options())

    def url(self, name, *, method="GET", expire=3600, response_headers=None):
        """Use account-key SAS signing for names requiring URL path encoding."""
        key = self._key(name)
        method = method.upper()
        # Azurite rejects obstore SAS URLs for escaped keys, while Azure SDK SAS works.
        # Remove this path only after real Azure and emulator signed-URL tests pass.
        if method in ("GET", "HEAD") and quote(key, safe="/") != key:
            if expire <= 0:
                raise ValueError("expire must be positive")
            return self._sign_with_headers(key, method, expire, response_headers or {})
        return super().url(name, method=method, expire=expire, response_headers=response_headers)

    def _sign_with_headers(self, key, method, expire, response_headers):
        """Sign supported response overrides with an Azure blob SAS token."""
        if method not in ("GET", "HEAD"):
            raise ValueError("Azure response overrides are supported for GET/HEAD only")
        try:
            from azure.storage.blob import BlobSasPermissions, generate_blob_sas
        except ImportError as exc:
            raise ImportError(
                "Install pulpcore[obstore,azure] for signed Azure response overrides"
            ) from exc
        account = (
            self.signing_account_name
            or self.config.get("account_name")
            or os.getenv("AZURE_STORAGE_ACCOUNT_NAME")
        )
        account_key = (
            self.signing_account_key
            or self.config.get("account_key")
            or os.getenv("AZURE_STORAGE_ACCOUNT_KEY")
        )
        if not account or not account_key:
            raise ValueError(
                "Azure response overrides require signing_account_name and signing_account_key"
            )
        sas_options = {}
        for header, value in response_headers.items():
            parameter = _SAS_RESPONSE_PARAMETERS.get(header.lower())
            if parameter is None:
                raise ValueError(f"Azure cannot sign response header {header!r}")
            sas_options[parameter] = value
        token = generate_blob_sas(
            account_name=account,
            container_name=self.container_name,
            blob_name=key,
            account_key=account_key,
            permission=BlobSasPermissions(read=True),
            expiry=datetime.now(UTC) + timedelta(seconds=expire),
            **sas_options,
        )
        endpoint = (
            self.signing_endpoint
            or self.config.get("endpoint")
            or f"https://{account}.blob.core.windows.net"
        )
        return f"{endpoint.rstrip('/')}/{quote(self.container_name)}/{quote(key, safe='/')}?{token}"
