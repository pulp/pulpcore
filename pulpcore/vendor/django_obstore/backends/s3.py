"""S3 and S3-compatible Django storage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode

from django.utils.deconstruct import deconstructible
from obstore.store import S3Store

from pulpcore.vendor.django_obstore.base import BaseObstoreStorage

_RESPONSE_PARAMETERS = {
    "content-disposition": "ResponseContentDisposition",
    "content-type": "ResponseContentType",
    "content-language": "ResponseContentLanguage",
    "content-encoding": "ResponseContentEncoding",
    "cache-control": "ResponseCacheControl",
    "expires": "ResponseExpires",
}


@deconstructible
class S3Storage(BaseObstoreStorage):
    """Store Django files in S3 or an S3-compatible bucket.

    Optional `signing_config` supplies botocore client arguments for URLs with
    response overrides. CloudFront options instead sign URLs for a custom CDN
    domain with the supplied PEM-encoded private key.
    """

    def __init__(
        self,
        bucket: str,
        *,
        signing_config: dict | None = None,
        cloudfront_domain: str | None = None,
        cloudfront_key_id: str | None = None,
        cloudfront_private_key: str | bytes | None = None,
        **kwargs,
    ):
        """Configure a bucket, optional SDK signer, and optional CloudFront."""
        if not bucket:
            raise ValueError("bucket is required")
        self.bucket = bucket
        self.signing_config = dict(signing_config or {})
        self.cloudfront_domain = cloudfront_domain
        self.cloudfront_key_id = cloudfront_key_id
        self.cloudfront_private_key = cloudfront_private_key
        if cloudfront_domain and not (cloudfront_key_id and cloudfront_private_key):
            raise ValueError("CloudFront requires a key ID and private key")
        super().__init__(**kwargs)

    def _make_store(self):
        """Build an obstore S3 store using its native credential chain."""
        # obstore #571 omits AWS_PROFILE; callers needing it pass a boto3 provider.
        return S3Store(self.bucket, **self._store_options())

    def url(self, name, *, method="GET", expire=3600, response_headers=None):
        """Use CloudFront signing when configured, otherwise provider signing."""
        if self.cloudfront_domain:
            return self._cloudfront_url(
                self._key(name), method.upper(), expire, response_headers or {}
            )
        return super().url(name, method=method, expire=expire, response_headers=response_headers)

    def _sign_with_headers(self, key, method, expire, response_headers):
        """Include supported S3 response query parameters in a signed URL."""
        try:
            import botocore.session
            from botocore.config import Config
        except ImportError as exc:
            raise ImportError(
                "Install pulpcore[obstore,s3] for signed S3 response overrides"
            ) from exc
        params = {"Bucket": self.bucket, "Key": key}
        for header, value in response_headers.items():
            parameter = _RESPONSE_PARAMETERS.get(header.lower())
            if parameter is None:
                raise ValueError(f"S3 cannot sign response header {header!r}")
            params[parameter] = value
        client_config = self.signing_config.copy()
        if not client_config:
            config = {key.lower(): value for key, value in self.config.items()}
            client_config = {
                "region_name": config.get("region") or config.get("aws_region"),
                "endpoint_url": config.get("endpoint") or config.get("aws_endpoint"),
                "aws_access_key_id": config.get("access_key_id") or config.get("aws_access_key_id"),
                "aws_secret_access_key": config.get("secret_access_key")
                or config.get("aws_secret_access_key"),
                "aws_session_token": config.get("session_token") or config.get("aws_session_token"),
            }
            client_config = {
                key: value for key, value in client_config.items() if value is not None
            }
        if "config" not in client_config:
            config_options = {"signature_version": "s3v4"}
            if client_config.get("endpoint_url"):
                config_options["s3"] = {"addressing_style": "path"}
            client_config["config"] = Config(**config_options)
        client = botocore.session.get_session().create_client("s3", **client_config)
        return client.generate_presigned_url(
            "get_object", Params=params, ExpiresIn=expire, HttpMethod=method
        )

    def _cloudfront_url(self, key, method, expire, response_headers):
        """Sign a custom-domain URL, including query overrides, with RSA-SHA1."""
        if method not in ("GET", "HEAD"):
            raise ValueError("CloudFront signed URLs support GET and HEAD only")
        if expire <= 0:
            raise ValueError("expire must be positive")
        try:
            from botocore.signers import CloudFrontSigner
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import padding
        except ImportError as exc:
            raise ImportError("Install pulpcore[obstore,s3] for CloudFront signing") from exc
        query = {}
        for header, value in response_headers.items():
            if header.lower() not in _RESPONSE_PARAMETERS:
                raise ValueError(f"CloudFront cannot sign response header {header!r}")
            query[f"response-{header.lower()}"] = value
        domain = self.cloudfront_domain.rstrip("/")
        if not domain.startswith(("http://", "https://")):
            domain = f"https://{domain}"
        url = f"{domain}/{quote(key, safe='/')}"
        if query:
            url += "?" + urlencode(query)
        key_data = self.cloudfront_private_key
        if isinstance(key_data, str):
            key_data = key_data.encode()
        private_key = serialization.load_pem_private_key(key_data, password=None)

        def rsa_signer(message):
            """Sign a CloudFront canned policy with the configured key."""
            return private_key.sign(message, padding.PKCS1v15(), hashes.SHA1())

        signer = CloudFrontSigner(self.cloudfront_key_id, rsa_signer)
        expires_at = datetime.now(UTC) + timedelta(seconds=expire)
        return signer.generate_presigned_url(url, date_less_than=expires_at)
