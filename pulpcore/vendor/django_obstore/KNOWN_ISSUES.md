# Upstream issues and local workarounds

This copy documents the bundled django-obstore code. The extra names below refer to the
standalone package. For Pulp, install `pulpcore[obstore]` with the `s3`, `azure`, or
`google` extra for the provider you use.

Status was reviewed on 2026-12-04. Recheck upstream before removing a
workaround or enabling a deployment mode not covered by the emulator suite.

## Workarounds in this package

| Issue | Why this package works around it | When the workaround can be removed |
| --- | --- | --- |
| [obstore #746: response overrides in `sign()`](https://github.com/developmentseed/obstore/issues/746) | Rust object_store 0.14.2 supports signed query parameters, but the obstore 0.12.1 Python signer does not expose them. S3, Azure, and GCS use optional provider SDK signers for these URLs. | Remove an SDK path only after obstore exposes signed override parameters for that provider and the integration tests fetch URLs and verify response headers. |
| [obstore #731: explicit GCS signing credentials](https://github.com/developmentseed/obstore/issues/731) | The native GCS signer cannot accept an explicit signing credential; `GCSStorage` uses the Google SDK for all URLs when `signing_credentials` is supplied. | Prefer obstore when a released version accepts explicit credentials and V4 URLs work with a local service-account key and the intended production credential mode. |
| Azure signed URLs for escaped keys; not yet assigned upstream | Azurite 3.35.0 returns 403 for obstore-signed GET URLs containing spaces, `&`, `#`, or Unicode; the Azure SDK account-key SAS signer succeeds for the same objects. `AzureStorage.url()` uses that signer for GET/HEAD names needing URL encoding. This requires the `azure-signing` extra and an account key. | First test the same reproduction against real Azure. If it fails there, file an obstore issue with a minimal reproduction; if it is emulator-only, file with Azurite. Remove the fallback only after the affected signer/server is fixed and signed-URL integration tests pass for escaped names. |
| [obstore #571: AWS named profiles](https://github.com/developmentseed/obstore/issues/571) (closed by design) | Native obstore credentials do not resolve `AWS_PROFILE`/SSO. Opt in to the `aws-profile` extra and pass `Boto3CredentialProvider` to `credential_provider`. | No upstream fix is currently promised. Stop using this path only if native profile support returns or deployments no longer need profiles/SSO. |

## Remaining upstream limitations

- [obstore #429: `//` in an existing key](https://github.com/developmentseed/obstore/issues/429): one externally written malformed key can abort a listing, including Azure flat-namespace and reported S3 cases. This backend normalizes names it writes, but cannot skip or repair legacy keys through obstore. Audit existing buckets/containers for such keys before relying on `listdir()`. Remove this caveat after obstore (or its `object_store` dependency) can list them or the affected data has been safely migrated.
- [obstore #546: GCS requester-pays](https://github.com/developmentseed/obstore/issues/546): there is no supported billing-project option identified in the issue. Do not use this backend for requester-pays buckets until obstore supports that configuration and an integration test covers it. This is an existing upstream request, not a new report to file.
- [obstore #778: presigned multipart-part URLs](https://github.com/developmentseed/obstore/issues/778): `sign()` cannot include `uploadId` and `partNumber`. Normal Django `save()` is unaffected because obstore performs its own multipart upload. Browser-direct multipart uploads would need another signer or an obstore fix and new tests.
- [obstore #411: web-identity credentials](https://github.com/developmentseed/obstore/issues/411): an older 0.5.0 report describes a TLS failure with `AWS_WEB_IDENTITY_TOKEN_FILE` and `AWS_ROLE_ARN`; it has not been confirmed on obstore 0.12. Smoke-test this authentication mode in the deployment environment and provide a fresh reproduction upstream only if it still fails.

## Recent upstream reports

- [obstore #816](https://github.com/developmentseed/obstore/issues/816): DNS work may outlive a cancelled network operation. Test recovery from resolver failures when evaluating this library in long-running services.
- [obstore #819](https://github.com/developmentseed/obstore/issues/819): a Python async credential provider may fail during refresh mid-upload. The synchronous storage API and native credential providers do not exercise the reported path.
- [obstore #809](https://github.com/developmentseed/obstore/issues/809): `put_async(Path)` may block the event loop while opening a file. Django uploads here pass file-like objects or chunks to the synchronous API.
- [obstore #754](https://github.com/developmentseed/obstore/issues/754): with a custom S3 endpoint, obstore expects the endpoint hostname to include the bucket when virtual-hosted addressing is enabled. Verify object operations and SDK-signed URLs use the same addressing style.

## Test-environment limits, not confirmed upstream bugs

- The GCS test server does not implement XML multipart uploads. Its large-write test is skipped. Test a large streamed write against a real GCS bucket before declaring that path production-verified. Remove the skip when the emulator supports it or CI can use a real bucket.
- The GCS test server accepts V4 URL requests without checking the signature. The suite verifies construction with an ephemeral signing key, but a real GCS signed-URL smoke test is still needed before relying on redirects in production.
- CloudFront signatures are checked cryptographically with a test key, but a real distribution's forwarding policy and response-header behavior are not covered. Test those policies before enabling a private CDN.
- In the restricted development sandbox, obstore asynchronous calls can appear to hang even for `MemoryStore`; the same call succeeds outside the sandbox. Do not file an obstore report for this without reproducing it in an unrestricted environment.

## Signing and async behavior

- Ordinary signed URLs can use obstore's native signer with supported credentials. Response
  overrides still require the relevant extra: `s3-signing` (botocore), `azure-signing`
  (azure-storage-blob), or `gcs-signing` (google-cloud-storage). CloudFront uses the
  separate `cloudfront` extra. The GCS credential and Azure escaped-key cases above
  can require an SDK even without response overrides.
- `aopen_stream()` and `aread()` provide native async ranged reads via obstore's
  `get_async()` and async byte stream. Django's ordinary storage methods, including
  `open()`, `save()`, and `url()`, remain synchronous. To avoid Python executor
  work when serving bytes, the caller must use the async stream API directly.

## Application integration checks

- Applications replacing another storage backend should verify that they construct the new backend from their existing settings and preserve persisted identifiers and object keys.
- Compare production django-storages options before switching writes. Automatic gzip compression, ACL defaults, storage-class selection, and server-side encryption parameters are not mapped by this package. Verify resulting object metadata, permissions, and encryption explicitly.
- With `file_overwrite=False`, this package spools the input to disk for create-only
  retries, and the conditional PUT may buffer in obstore. In overwrite mode the
  normal upload path does not make this temporary copy.
- Pulp's experimental adapter separately checks for an existing artifact key and
  hashes a temporary copy of a new artifact before uploading it. This is Pulp's
  content-addressed storage policy. It is not part of this package's upload path.
