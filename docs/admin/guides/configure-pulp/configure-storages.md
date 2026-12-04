# Configure Storage Backend

Pulp bundles supported object-storage backends based on [django-storages](https://django-storages.readthedocs.io).
Use the `pulpcore.vendor.storages` import paths when selecting a backend in Django's `STORAGES` setting.
See the reference for the [`STORAGES` settings](site:pulpcore/docs/admin/reference/settings/#storages).

## Modifying the settings

The settings can be updated via the `settings.py` file or through environment variables
and have support to dynaconf merge features.
The means to modify them will depend on your deployment option.

When upgrading a deployment with a custom `STORAGES` setting, change Pulp backend implementation
paths from `storages.backends.*` to `pulpcore.vendor.storages.backends.*`. Pulp selects the
implementation for each Domain storage type internally; `DOMAIN_STORAGE_BACKENDS` is not a
supported deployment setting. Domain API `storage_class` values remain the historical
`storages.backends.*` identifiers.

Learn more on the [Settings Introduction](site:pulpcore/docs/admin/guides/configure-pulp/).

## Try django-obstore

Pulp bundles django-obstore for experimental S3 and Azure support. Install the `obstore`
extra and the extras for the providers you plan to use in the Python environment of each
Pulp service. For example, to use S3 and Azure:

```bash
python -m pip install 'pulpcore[obstore,s3,azure]'
```

To switch non-default S3 Domains, set `DOMAIN_STORAGE_OBSTORE_BACKENDS = ["s3"]`. Use
`["azure"]` for Azure or `["s3", "azure"]` for both. This uses the existing Domain API,
settings, and object keys. No database migration is needed. Removing a provider from the
list switches it back on the next process restart. Keep the bucket or container and
`location` prefix the same across both implementations. Verify that each can read objects
written by the other before rolling out the setting.

The obstore adapters reuse existing artifact keys. For a new artifact, Pulp verifies the
SHA-256 digest against its key before uploading. This requires temporary disk space for
the artifact during the upload. The adapters require overwrite naming for ordinary
files so that Django does not generate alternate keys.

To switch the default Domain, use `pulpcore.app.obstore_storage.S3Storage` or
`pulpcore.app.obstore_storage.AzureStorage` as `STORAGES["default"]["BACKEND"]`. Put
the supported legacy option names and values in `OPTIONS` explicitly, including the
bucket or container. The adapters do not read django-storages' global settings. S3 can
also use obstore's native credential chain when the default Domain omits explicit keys.
For an experimental default GCS Domain, use `pulpcore.app.obstore_storage.GCSStorage` with
django-obstore's native options and the `google` extra. This does not enable GCS
Domain creation through the API.

S3 supports explicit keys and session tokens, SigV4, path style custom endpoints, a
prefix, and signed CloudFront URLs. Verify that your CloudFront distribution forwards the
response query parameters. The adapter rejects gzip, custom ACLs, upload object parameters
(including explicit encryption or storage class),
public URL mode, and custom SDK or transfer settings. Azure supports account keys or a
shared-key connection string, prefixes, cache control, and SAS URLs. Set
`expiration_secs` for redirects to private containers. The adapter rejects Azure
token credentials, incoming SAS credentials, custom domains, and upload object parameters.
Keep the vendored django-storages implementation for Domains that depend on these settings.

## Local Filesystem (default)

### Example

In this example, the storage file permission and `MEDIA_ROOT` are overridden:

```python
STORAGES = {
    "default": {
        "BACKEND": "pulpcore.app.models.storage.FileSystem",
        "OPTIONS": {
            "file_permissions_mode": 0o600,
            "directory_permissions_mode": 0o600,
        },
    },
}
MEDIA_ROOT="/custom/media/root"  # default: /var/lib/pulp/media
```

Notes:

* The [`MEDIA_ROOT`](site:pulpcore/docs/admin/reference/settings/#media_root) setting specifies where Pulp
will save the files.
* Pulp customizes Django's default class, `django.core.files.storage.FileSystemStorage`. The original can't be used.
* There are some other related global definitions provided by django:
    * `MEDIA_URL`
    * `FILE_UPLOAD_PERMISSIONS`
    * `FILE_UPLOAD_DIRECTORY_PERMISSIONS`

Comprehensive options for Local Filesystem can be found in
[Django docs](https://docs.djangoproject.com/en/4.2/ref/files/storage/#django.core.files.storage.FileSystemStorage).

## Amazon S3

### Setup

Before you can configure Amazon S3 storage to use with Pulp, ensure that you complete the following steps
(consult the official Amazon S3 docs for precise steps).

1. Set up an AWS account.
2. Create an S3 bucket for Pulp to use.
3. In AWS Identity and Access Management (IAM), create a user that Pulp can use to access your S3 bucket.
4. Save the access key id and secret access key.

### Example

In this example, the storage uses a bucket called `pulp3` that is hosted in region `eu-central-1`:

```python
MEDIA_ROOT = ""
STORAGES = {
    "default": {
        "BACKEND": "pulpcore.vendor.storages.backends.s3.S3Storage",
        "OPTIONS": {
            "access_key": 'AKIAIT2Z5TDYPX3ARJBA',
            "secret_key": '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',
            "bucket_name": 'pulp3',
            "signature_version": "s3v4",
            "addressing_style": "path",
            "region_name": "eu-central-1",
        },
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}
```

Notes:

* `MEDIA_ROOT` must be set to an empty string.
* You can omit `access_key` and `secret_key` if:
    1. The system that hosts Pulp is running on AWS
    2. And the [`instance_profile`](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_use_switch-role-ec2_instance-profiles.html) provides access to the S3 bucket


### Configure AWS CloudFront for Content Distribution

Check out how to configure [django-storages to use CloudFront with URL signing](https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html#cloudfront-signed-urls).

Also, you can follow this [doc](https://github.com/aws-samples/amazon-cloudfront-signed-urls-using-lambda-secretsmanager/tree/main/2-Create_CloudFront_Distribution) to understand what you need to configure on AWS side.

You'll need:

- The standard options for a normal S3 Bucket (access_key, secret_key, bucket_name and region_name)
- A CloudFront Key ID (`cloudfront_key_id`)
- A CloudFront Key (`cloudfront_key`)
- And a Custom Domain (`custom_domain`)

When creating a `Domain` you can use the following payload:

The `storage_class` value is a historical API identifier. Keep using the `storages.backends.*`
value there; use the `pulpcore.vendor.storages.backends.*` path only in `STORAGES` settings.

```json
{
  "name": "cloudfront_storage",
  "storage_class": "storages.backends.s3.S3Storage",
  "storage_settings": {
    "access_key": "{aws_access_key}",
    "secret_key": "{aws_secret_key}",
    "bucket_name": "{aws_bucket_name}",
    "region_name": "{aws_region_name}",
    "default_acl": "private",
    "cloudfront_key_id": "{aws_cloudfront_key_id}",
    "cloudfront_key": "{aws_cloudfront_key}",
    "custom_domain": "{aws_cloudfront_custom_domain}"
  },
  "redirect_to_object_storage": true,
  "hide_guarded_distributions": false
}
```

=== "Create a new Domain"

    ```bash
    # We need to format our key to a JSON friendly format
    export CLOUDFRONT_KEY=$(cat keyfile.pem | jq -sR .)

    curl -X POST $BASE_HREF/pulp/default/api/v3/domains/ -d '{"name": "cloudfront_storage", "storage_class": "storages.backends.s3.S3Storage", "storage_settings": {"access_key": "{aws_access_key}", "secret_key": "{aws_secret_key}", "bucket_name": "{aws_bucket_name}", "region_name": "{aws_region_name}", "default_acl": "private", "cloudfront_key_id": "{aws_cloudfront_key_id}", "cloudfront_key": '"$CLOUDFRONT_KEY"', "custom_domain": "{aws_cloudfront_custom_domain}"}, "redirect_to_object_storage": true, "hide_guarded_distributions": false}' -H 'Content-Type: application/json'
    ```

=== "Create a new Domain using pulp-cli"

    ```bash
    export CLOUDFRONT_KEY=$(cat keyfile.pem | jq -sR .)

    pulp domain create --name cloudfront_test --storage-class storages.backends.s3.S3Storage --storage-settings '{"access_key": "{aws_access_key}", "secret_key": "{aws_secret_key}", "bucket_name": "{aws_bucket_name}", "region_name": "{aws_region_name}", "default_acl": "private", "cloudfront_key_id": "{aws_cloudfront_key_id}", "cloudfront_key": '"$CLOUDFRONT_KEY"', "custom_domain": "{aws_cloudfront_custom_domain}"}'
    ```

Create your remotes, repositories, and distributions under this domain and the requests will be redirected to the
CloudFront custom domain specified.

For the content response validators and cache policy that apply when a CDN is in front of Pulp, see
the [CDN caching guide](site:pulpcore/docs/admin/learn/cdn-caching/).


Comprehensive options for Amazon S3 can be found in
[`django-storages` docs](https://django-storages.readthedocs.io/en/latest/backends/amazon-S3.html#configuration-settings).

## S3 Compatible

The same S3 `storage_class` identifier can be used for S3 Compatible API services, such as [rustfs](https://rustfs.com/), [Ceph/RADOS](https://docs.ceph.com/en/reef/man/8/rados/) and [Backblaze B2](https://www.backblaze.com/cloud-storage).

The [django-storages](https://django-storages.readthedocs.io/en/latest/backends/s3_compatible/index.html) documentation
provides a reference for setting up some of these services.

## Azure Blob storage

### Setup

Before you can configure Azure Blob storage to use with Pulp, ensure that you complete the following steps
(consult the official Azure documentation for precise steps).

1. Set up an Azure account and create a storage account.
2. In your storage account, create a container under `Blob` service.
3. Obtain the access credentials so that you can later configure Pulp to access your Azure Blob storage. You can find the access credentials
   at the storage account level, at Access keys (these are automatically generated).

### Example

In this example, the storage uses a container called `pulp3` with the `pulp-account` username.

```python
MEDIA_ROOT = ""
STORAGES = {
    "default": {
        "BACKEND": "pulpcore.vendor.storages.backends.azure_storage.AzureStorage",
        "OPTIONS": {
            "account_name": 'pulp-account',
            "azure_container": 'pulp3',
            "account_key": 'Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==',
            "expiration_secs": 60,
            "overwrite_files": 'True',
            "location": 'pulp3'
        },
    },
}
```

Notes:

* `MEDIA_ROOT` must be set to an empty string.

Comprehensive options for Azure Blob can be found in
[`django-storages` docs](https://django-storages.readthedocs.io/en/latest/backends/azure.html#configuration-settings).
