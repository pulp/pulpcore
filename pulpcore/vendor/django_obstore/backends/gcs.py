"""Google Cloud Storage Django backend."""

from __future__ import annotations

import json
from datetime import timedelta

from django.utils.deconstruct import deconstructible
from obstore.store import GCSStore

from pulpcore.vendor.django_obstore.base import BaseObstoreStorage

_GCS_RESPONSE_PARAMETERS = {
    "content-disposition": "response_disposition",
    "content-type": "response_type",
}


@deconstructible
class GCSStorage(BaseObstoreStorage):
    """Store Django files in a Google Cloud Storage bucket.

    Optional `signing_credentials` must support signing for V4 URLs with
    response overrides. A service account in obstore `config` is reused when
    no separate signing credential is provided.
    """

    def __init__(
        self,
        bucket: str,
        *,
        signing_credentials=None,
        signing_project: str | None = None,
        signing_endpoint: str | None = None,
        **kwargs,
    ):
        """Configure a GCS bucket and optional V4 signing credentials."""
        if not bucket:
            raise ValueError("bucket is required")
        self.bucket = bucket
        self.signing_credentials = signing_credentials
        self.signing_project = signing_project
        self.signing_endpoint = signing_endpoint
        super().__init__(**kwargs)

    def _make_store(self):
        """Build an obstore GCS store."""
        return GCSStore(self.bucket, **self._store_options())

    def url(self, name, *, method="GET", expire=3600, response_headers=None):
        """Use an explicit SDK signer if supplied, otherwise obstore signing."""
        # obstore #731 cannot take explicit GCS signing credentials yet.
        # Prefer its signer once it supports these credentials and V4 tests pass.
        if self.signing_credentials is not None:
            method = method.upper()
            if expire <= 0:
                raise ValueError("expire must be positive")
            if response_headers and method not in ("GET", "HEAD"):
                raise ValueError("response header overrides require GET or HEAD")
            return self._sign_with_headers(self._key(name), method, expire, response_headers or {})
        return super().url(name, method=method, expire=expire, response_headers=response_headers)

    def _sign_with_headers(self, key, method, expire, response_headers):
        """Sign supported response overrides with Google Cloud Storage V4."""
        try:
            from google.cloud import storage
        except ImportError as exc:
            raise ImportError(
                "Install pulpcore[obstore,google] for signed GCS response overrides"
            ) from exc
        options = {}
        for header, value in response_headers.items():
            parameter = _GCS_RESPONSE_PARAMETERS.get(header.lower())
            if parameter is None:
                raise ValueError(f"GCS cannot sign response header {header!r}")
            options[parameter] = value
        credentials = self.signing_credentials
        if credentials is None and (
            "service_account" in self.config or "service_account_key" in self.config
        ):
            from google.oauth2 import service_account

            if "service_account_key" in self.config:
                credentials = service_account.Credentials.from_service_account_info(
                    json.loads(self.config["service_account_key"])
                )
            else:
                credentials = service_account.Credentials.from_service_account_file(
                    self.config["service_account"]
                )
        client = storage.Client(credentials=credentials, project=self.signing_project)
        endpoint = self.signing_endpoint or self.config.get("base_url")
        if endpoint:
            options["api_access_endpoint"] = endpoint
        return (
            client.bucket(self.bucket)
            .blob(key)
            .generate_signed_url(
                version="v4",
                method=method,
                expiration=timedelta(seconds=expire),
                **options,
            )
        )
