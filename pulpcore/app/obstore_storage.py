"""Adapt Pulp's object storage settings to the experimental django-obstore backends."""

import re
from hashlib import sha256
from tempfile import TemporaryFile
from urllib.parse import quote

from django.core.exceptions import ImproperlyConfigured
from django.core.files import File
from django.utils.deconstruct import deconstructible

from pulpcore.constants import STORAGE_BACKENDS, STORAGE_RESPONSE_MAP
from pulpcore.vendor.django_obstore.backends.azure import AzureStorage as ObstoreAzureStorage
from pulpcore.vendor.django_obstore.backends.gcs import GCSStorage as ObstoreGCSStorage
from pulpcore.vendor.django_obstore.backends.s3 import S3Storage as ObstoreS3Storage

_ARTIFACT_KEY = re.compile(r"artifact/(?:[0-9a-f-]{36}/)?([0-9a-f]{2})/([0-9a-f]{62})")


def _check_options(options, defaults):
    """Reject settings with no equivalent in this adapter without exposing their values."""
    unsupported = sorted(
        key for key, value in options.items() if key not in defaults or value != defaults[key]
    )
    if unsupported:
        raise ImproperlyConfigured(
            f"django-obstore does not support these storage options: {', '.join(unsupported)}."
        )


class _PulpStorage:
    """Apply Pulp's artifact key and download URL policies."""

    def __init__(self, *args, file_overwrite=True, **kwargs):
        """Require exact names for Pulp files, including concurrent artifact writes."""
        if not file_overwrite:
            raise ImproperlyConfigured("Pulp storage requires deterministic file names.")
        super().__init__(*args, file_overwrite=True, **kwargs)

    def save(self, name, content, max_length=None):
        """Reuse existing artifact keys and verify the digest before writing a new one."""
        name = self.get_available_name(name if name is not None else content.name)
        match = _ARTIFACT_KEY.fullmatch(name or "")
        if not match:
            return super().save(name, content, max_length=max_length)
        if max_length is not None and len(name) > max_length:
            raise ValueError("Artifact key exceeds max_length.")
        if self.exists(name):
            return name

        digest = sha256()
        content = content if hasattr(content, "chunks") else File(content, name)
        # An independent spool lets us validate and then upload exactly the same bytes.
        # A concurrent writer using this adapter can only upload bytes with the same digest.
        with TemporaryFile() as spool:
            for chunk in content.chunks():
                digest.update(chunk)
                spool.write(chunk)
            if digest.hexdigest() != "".join(match.groups()):
                raise ValueError("Artifact content does not match its storage key.")
            spool.seek(0)
            verified = File(spool, name)
            verified.content_type = getattr(content, "content_type", None)
            return super().save(name, verified, max_length=max_length)

    def _open(self, name, mode="rb"):
        """Require artifact writes to go through the digest checks in save()."""
        if mode == "wb" and _ARTIFACT_KEY.fullmatch(self.get_available_name(name)):
            raise NotImplementedError("Use save() to write a Pulp artifact.")
        return super()._open(name, mode=mode)

    def pulp_url(self, name, headers=None, method=None):
        """Sign the provider's supported subset of Pulp's response overrides."""
        supported = STORAGE_RESPONSE_MAP[self.backend_id]
        return self.url(
            name,
            method=method or "GET",
            expire=self.url_expiry,
            response_headers={
                key: value for key, value in (headers or {}).items() if key in supported
            },
        )


@deconstructible
class S3Storage(_PulpStorage, ObstoreS3Storage):
    """S3 adapter for the subset of django-storages options supported by obstore."""

    backend_id = STORAGE_BACKENDS.S3

    def __init__(
        self,
        bucket_name,
        *,
        access_key=None,
        secret_key=None,
        security_token=None,
        region_name=None,
        endpoint_url=None,
        addressing_style=None,
        signature_version=None,
        querystring_expire=3600,
        location="",
        file_overwrite=True,
        custom_domain=None,
        cloudfront_key_id=None,
        cloudfront_key=None,
        use_ssl=True,
        **options,
    ):
        """Translate bucket, prefix, credentials and signing options."""
        # The gzip content type list has no effect with gzip disabled.
        options.pop("gzip_content_types", None)
        _check_options(
            options,
            {
                "session_profile": False,
                "object_parameters": {},
                "querystring_auth": True,
                "file_name_charset": "utf-8",
                "gzip": False,
                "url_protocol": "https:",
                "proxies": None,
                "verify": None,
                "max_memory_size": 0,
                "default_acl": None,
                "use_threads": True,
                "transfer_config": None,
                "client_config": None,
            },
        )
        if not use_ssl and endpoint_url is None:
            raise ImproperlyConfigured(
                "An explicit HTTP endpoint is required when use_ssl is false."
            )
        if (
            addressing_style not in (None, "path", "virtual")
            or (endpoint_url and addressing_style == "virtual")
            or signature_version not in (None, "s3v4")
        ):
            raise ImproperlyConfigured(
                "django-obstore requires SigV4 and path style for custom S3 endpoints."
            )
        if any((custom_domain, cloudfront_key_id, cloudfront_key)) and not all(
            (custom_domain, cloudfront_key_id, cloudfront_key)
        ):
            raise ImproperlyConfigured(
                "django-obstore custom S3 domains require CloudFront signing."
            )
        if bool(access_key) != bool(secret_key) or (security_token and not access_key):
            raise ImproperlyConfigured(
                "S3 requires both access_key and secret_key for explicit credentials."
            )
        if querystring_expire <= 0:
            raise ImproperlyConfigured("querystring_expire must be positive.")
        self.url_expiry = querystring_expire
        config = {
            "access_key_id": access_key,
            "secret_access_key": secret_key,
            "session_token": security_token,
            "region": region_name,
            "endpoint": endpoint_url,
            "virtual_hosted_style_request": addressing_style == "virtual"
            if addressing_style
            else None,
        }
        from botocore.config import Config

        # Match the endpoint and addressing style on object requests and SDK-signed redirects.
        signing = {
            "aws_access_key_id": access_key,
            "aws_secret_access_key": secret_key,
            "aws_session_token": security_token,
            "region_name": region_name,
            "endpoint_url": endpoint_url,
            "config": Config(
                signature_version="s3v4",
                s3={"addressing_style": addressing_style or ("path" if endpoint_url else "auto")},
            ),
        }
        super().__init__(
            bucket_name,
            prefix=location,
            file_overwrite=file_overwrite,
            config={key: value for key, value in config.items() if value is not None},
            client_options={
                "allow_http": bool(endpoint_url and endpoint_url.startswith("http://"))
            },
            signing_config={key: value for key, value in signing.items() if value is not None},
            cloudfront_domain=custom_domain,
            cloudfront_key_id=cloudfront_key_id,
            cloudfront_private_key=cloudfront_key,
        )

    def url(self, name, *, method="GET", expire=None, response_headers=None):
        """Apply the configured signing lifetime to ordinary Django URL calls too."""
        return super().url(
            name,
            method=method,
            expire=self.url_expiry if expire is None else expire,
            response_headers=response_headers,
        )


@deconstructible
class AzureStorage(_PulpStorage, ObstoreAzureStorage):
    """Azure adapter for account-key access and optional SAS download URLs."""

    backend_id = STORAGE_BACKENDS.AZURE

    def __init__(
        self,
        azure_container,
        *,
        account_name=None,
        account_key=None,
        connection_string=None,
        expiration_secs=None,
        location="",
        overwrite_files=True,
        azure_ssl=True,
        cache_control=None,
        timeout=20,
        **options,
    ):
        """Translate account-key or connection-string configuration."""
        _check_options(
            options,
            {
                "object_parameters": {},
                "upload_max_conn": 2,
                "max_memory_size": 2 * 1024 * 1024,
                "sas_token": None,
                "endpoint_suffix": "core.windows.net",
                "custom_domain": None,
                "token_credential": None,
                "api_version": None,
            },
        )
        endpoint = None
        protocol = "https" if azure_ssl else "http"
        suffix = "core.windows.net"
        if connection_string:
            try:
                fields = dict(
                    part.split("=", 1) for part in connection_string.rstrip(";").split(";")
                )
            except ValueError:
                raise ImproperlyConfigured("Invalid Azure connection string.") from None
            if set(fields) - {
                "AccountName",
                "AccountKey",
                "BlobEndpoint",
                "DefaultEndpointsProtocol",
                "EndpointSuffix",
            }:
                raise ImproperlyConfigured("Unsupported fields in Azure connection string.")
            account_name = fields.get("AccountName")
            account_key = fields.get("AccountKey")
            endpoint = fields.get("BlobEndpoint")
            protocol = fields.get("DefaultEndpointsProtocol", "https")
            suffix = fields.get("EndpointSuffix", suffix)
        if not account_name or not account_key:
            raise ImproperlyConfigured("django-obstore requires an Azure account name and key.")
        if expiration_secs is not None and expiration_secs < 0:
            raise ImproperlyConfigured("expiration_secs must be non-negative.")
        self.url_expiry = expiration_secs
        if not endpoint:
            endpoint = f"{protocol}://{account_name}.blob.{suffix}"
        if not endpoint.startswith(("http://", "https://")):
            raise ImproperlyConfigured("Azure requires an HTTP or HTTPS blob endpoint.")
        super().__init__(
            azure_container,
            prefix=location,
            file_overwrite=overwrite_files,
            config={"account_name": account_name, "account_key": account_key, "endpoint": endpoint},
            client_options={"allow_http": endpoint.startswith("http://"), "timeout": f"{timeout}s"},
            default_attributes={"Cache-Control": cache_control} if cache_control else None,
        )

    def url(self, name, *, method="GET", expire=None, response_headers=None):
        """Preserve Azure's unsigned URL behavior when no expiration is configured."""
        expire = self.url_expiry if expire is None else expire
        if not expire:
            key = quote(self._key(name), safe="/")
            endpoint = self.config["endpoint"].rstrip("/")
            return f"{endpoint}/{quote(self.container_name)}/{key}"
        return super().url(name, method=method, expire=expire, response_headers=response_headers)


@deconstructible
class GCSStorage(_PulpStorage, ObstoreGCSStorage):
    """Expose django-obstore's native GCS options for the default Domain."""

    backend_id = STORAGE_BACKENDS.GCS
    url_expiry = 86400
