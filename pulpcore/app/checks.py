from pathlib import Path

from django.conf import settings
from django.core.checks import (
    Debug as CheckDebug,
)
from django.core.checks import (
    Error as CheckError,
)
from django.core.checks import (
    Tags,
    register,
)
from django.core.checks import (
    Warning as CheckWarning,
)
from django.db.models import Q
from django.utils.module_loading import import_string

from pulpcore import constants


@register()
def domain_storage_obstore_backends(app_configs, **kwargs):
    """Validate the experimental provider selection and its optional dependency."""
    from pulpcore.app.storage_backends import backend_class

    selected = settings.DOMAIN_STORAGE_OBSTORE_BACKENDS
    if not isinstance(selected, list) or any(
        value not in (constants.STORAGE_BACKENDS.S3, constants.STORAGE_BACKENDS.AZURE)
        for value in selected
    ):
        return [
            CheckError(
                "DOMAIN_STORAGE_OBSTORE_BACKENDS must be a list containing only 's3' or 'azure'.",
                id="pulpcore.E006",
            )
        ]
    if selected:
        try:
            backend_class(selected[0])
        except ImportError:
            return [
                CheckError(
                    "Install pulpcore[obstore] to enable DOMAIN_STORAGE_OBSTORE_BACKENDS.",
                    id="pulpcore.E006",
                )
            ]
    return []


@register()
def storage_redirect_backend(app_configs, **kwargs):
    """Reject default storage that the content app cannot serve with redirects."""
    from pulpcore.app.storage_backends import backend_id

    if not settings.REDIRECT_TO_OBJECT_STORAGE:
        return []
    path = settings.STORAGES["default"]["BACKEND"]
    backend = backend_id(path)
    if backend in {
        constants.STORAGE_BACKENDS.FILESYSTEM,
        constants.STORAGE_BACKENDS.S3,
        constants.STORAGE_BACKENDS.AZURE,
        constants.STORAGE_BACKENDS.GCS,
    }:
        return []

    # An unregistered default backend can still redirect through Pulp's URL hook.
    try:
        implementation = import_string(path)
    except (ImportError, AttributeError):
        implementation = None
    if callable(getattr(implementation, "pulp_url", None)):
        return []

    return [
        CheckError(
            "STORAGES['default']['BACKEND'] must map to a supported storage type "
            "or implement pulp_url when REDIRECT_TO_OBJECT_STORAGE is enabled.",
            id="pulpcore.E003",
        )
    ]


@register(deploy=True)
def secret_key_check(app_configs, **kwargs):
    messages = []
    if getattr(settings, "SECRET_KEY", "SECRET") == "SECRET":
        messages.append(
            CheckError(
                "SECRET_KEY is a required setting but it was not configured. It does not "
                "come pre-configured by the installation and it should be set to a unique, "
                "unpredictable value.",
                id="pulpcore.E001",
            )
        )
    return messages


@register(deploy=True)
def storage_paths(app_configs, **kwargs):
    warnings = []

    from pulpcore.app.storage_backends import default_backend_id

    if default_backend_id() == constants.STORAGE_BACKENDS.FILESYSTEM:
        try:
            media_root_dev = Path(settings.MEDIA_ROOT).stat().st_dev
        except OSError:
            media_root_dev = None
            warnings.append(
                CheckWarning(
                    "Your MEDIA_ROOT setting points to a path that does not exist.",
                    id="pulpcore.W001",
                )
            )

        try:
            working_dir_dev = Path(settings.WORKING_DIRECTORY).stat().st_dev
        except OSError:
            working_dir_dev = None
            warnings.append(
                CheckWarning(
                    "Your WORKING_DIRECTORY setting points to a path that does not exist.",
                    id="pulpcore.W002",
                )
            )

        if media_root_dev and media_root_dev != working_dir_dev:
            warnings.append(
                CheckWarning(
                    "MEDIA_ROOT and WORKING_DIRECTORY are on different filesystems. "
                    "It is highly recommended that these live on the same filesystem",
                    id="pulpcore.W003",
                )
            )

    return warnings


@register(Tags.database)
def check_artifact_checksums(app_configs, **kwargs):
    from pulpcore.app.models import Artifact, RemoteArtifact

    messages = []
    allowed = set(settings.ALLOWED_CONTENT_CHECKSUMS)
    forbidden = set(constants.ALL_KNOWN_CONTENT_CHECKSUMS).difference(allowed)

    try:
        for checksum in allowed:
            if Artifact.objects.filter(**{checksum: None}).exists():
                messages.append(
                    CheckError(
                        f"There have been identified artifacts missing checksum '{checksum}'. "
                        "Run 'pulpcore-manager handle-artifact-checksums' first to populate "
                        "missing artifact checksums.",
                        id="pulpcore.E002",
                    )
                )
        for checksum in forbidden:
            if Artifact.objects.exclude(**{checksum: None}).exists():
                messages.append(
                    CheckWarning(
                        f"There have been identified artifacts with forbidden checksum "
                        f"'{checksum}'. Run 'pulpcore-manager handle-artifact-checksums' "
                        "to unset forbidden checksums.",
                        id="pulpcore.W004",
                    )
                )

        has_any_checksum = ~Q(**{c: None for c in constants.ALL_KNOWN_CONTENT_CHECKSUMS})
        missing_allowed = Q(**{c: None for c in allowed})
        if RemoteArtifact.objects.filter(has_any_checksum & missing_allowed).exists():
            messages.append(
                CheckWarning(
                    "Detected remote content without allowed checksums. "
                    "Run 'pulpcore-manager handle-artifact-checksums --report' to "
                    "view this content.",
                    id="pulpcore.W005",
                )
            )
    except Exception:
        messages.append(
            CheckDebug(
                "Skipping artifact checksum checks (table may not exist yet).",
                id="pulpcore.D001",
            )
        )

    return messages


_WORKLOAD_IDENTITY_BACKEND = "pulpcore.app.workload_identity.backend.WorkloadIdentityBackend"


@register(deploy=True)
def workload_identity_reserved_username(app_configs, **kwargs):
    if _WORKLOAD_IDENTITY_BACKEND not in settings.AUTHENTICATION_BACKENDS:
        return []

    from pulpcore.app.workload_identity import config

    messages = []
    if not config.config():
        return messages

    username = config.basic_username()
    try:
        from django.contrib.auth import get_user_model

        collides = get_user_model().objects.filter(username=username).exists()
    except Exception:
        return messages

    if collides:
        messages.append(
            CheckWarning(
                f"The WORKLOAD_IDENTITY basic_auth_username '{username}' is also a database user. "
                "A token presented with this username over Basic auth is validated as a workload "
                "identity token, not as that user's password. Set basic_auth_username to a name "
                "that is not a real user to avoid ambiguity.",
                id="pulpcore.W006",
            )
        )

    return messages


@register(deploy=True)
def workload_identity_domain_scopes(app_configs, **kwargs):
    if _WORKLOAD_IDENTITY_BACKEND not in settings.AUTHENTICATION_BACKENDS:
        return []

    from pulpcore.app.workload_identity import config

    messages = []
    if settings.DOMAIN_ENABLED or not config.config():
        return messages

    uses_domain = any(
        grant.get("scope", {}).get("type") == "domain" or "domain" in grant.get("scope", {})
        for provider in config.providers().values()
        for rule in provider.get("rules", [])
        for grant in rule.get("grants", [])
    )
    if uses_domain:
        messages.append(
            CheckWarning(
                "WORKLOAD_IDENTITY has grant scopes that reference a domain, but DOMAIN_ENABLED is "
                "False. Domain scoping has no effect while domains are disabled.",
                id="pulpcore.W007",
            )
        )

    return messages


@register(deploy=True)
def workload_identity_unqualified_name_scopes(app_configs, **kwargs):
    if _WORKLOAD_IDENTITY_BACKEND not in settings.AUTHENTICATION_BACKENDS:
        return []

    from pulpcore.app.workload_identity import config

    messages = []
    if not settings.DOMAIN_ENABLED or not config.config():
        return messages

    risky = False
    for provider in config.providers().values():
        for rule in provider.get("rules", []):
            for grant in rule.get("grants", []):
                scope = grant.get("scope", {})
                if (
                    scope.get("type") == "object"
                    and "name" in scope
                    and "domain" not in scope
                    and "prn" not in scope
                ):
                    risky = True

    if risky:
        messages.append(
            CheckWarning(
                "WORKLOAD_IDENTITY has object scopes matched by name only while DOMAIN_ENABLED is "
                "True. A bare name matches that object in every domain, breaking domain isolation. "
                "Add a 'domain' to the scope or use a 'prn'.",
                id="pulpcore.W008",
            )
        )

    return messages
