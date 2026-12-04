"""Verify historical default-storage paths during Pulp settings initialization."""

import importlib.util
import json
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    ("legacy", "module", "expected"),
    [
        (
            "storages.backends.s3.S3Storage",
            "boto3",
            "pulpcore.vendor.storages.backends.s3.S3Storage",
        ),
        (
            "storages.backends.s3boto3.S3Boto3Storage",
            "boto3",
            "pulpcore.vendor.storages.backends.s3.S3Storage",
        ),
        (
            "storages.backends.azure_storage.AzureStorage",
            "azure.storage.blob",
            "pulpcore.vendor.storages.backends.azure_storage.AzureStorage",
        ),
        (
            "storages.backends.gcloud.GoogleCloudStorage",
            "google.cloud.storage",
            "pulpcore.vendor.storages.backends.gcloud.GoogleCloudStorage",
        ),
        (
            "django.core.files.storage.FileSystemStorage",
            "django",
            "django.core.files.storage.filesystem.FileSystemStorage",
        ),
    ],
)
def test_legacy_default_storage_resolves_on_startup(tmp_path, legacy, module, expected):
    """Django can instantiate a configured legacy path with its original options."""
    try:
        available = importlib.util.find_spec(module)
    except ModuleNotFoundError:
        available = None
    if available is None:
        pytest.skip(f"{module} is not installed")

    storage_settings = {
        "default": {"BACKEND": legacy, "OPTIONS": {"location": "test-prefix"}},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
        "secondary": {"BACKEND": "example.custom.Storage", "OPTIONS": {"key": "value"}},
    }
    config = tmp_path / "settings.py"
    config.write_text(f"SECRET_KEY = 'test-key'\nSTORAGES = {storage_settings!r}\n")
    env = os.environ.copy()
    env["DJANGO_SETTINGS_MODULE"] = "pulpcore.app.settings"
    env["PULP_SETTINGS"] = str(config)
    env["PULP_SECRET_KEY"] = "test-key"
    env.pop("PULP_STORAGES", None)
    code = """
import json
import sys
sys.argv[0] = 'pytest'
from django.conf import settings
from django.core.files.storage import storages
storage = storages['default']
print(json.dumps({
    'backend': settings.STORAGES['default']['BACKEND'],
    'options': settings.STORAGES['default']['OPTIONS'],
    'class': type(storage).__module__ + '.' + type(storage).__name__,
    'location': storage.location,
    'secondary': settings.STORAGES['secondary'],
    'staticfiles': settings.STORAGES['staticfiles'],
}))
"""
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    configured = json.loads(result.stdout.strip().splitlines()[-1])
    assert configured["backend"] == (legacy if module == "django" else expected)
    assert configured["class"] == expected
    assert configured["options"] == storage_settings["default"]["OPTIONS"]
    assert configured["location"].endswith("test-prefix")
    assert configured["secondary"] == storage_settings["secondary"]
    assert configured["staticfiles"] == storage_settings["staticfiles"]
