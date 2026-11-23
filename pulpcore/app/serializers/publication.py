import re
from gettext import gettext as _

from django.conf import settings
from django.db.models import Q
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from pulpcore.app import models
from pulpcore.app.role_util import get_groups_with_perms, get_users_with_perms
from pulpcore.app.serializers import (
    BaseURLField,
    DetailIdentityField,
    DetailRelatedField,
    DomainUniqueValidator,
    GetOrCreateSerializerMixin,
    ModelSerializer,
    RegexValidator,
    RelativePathField,
    RepositoryVersionRelatedField,
    pulp_labels_validator,
)
from pulpcore.app.serializers.user import GroupSerializer, GroupUserSerializer
from pulpcore.app.util import get_domain, get_prn


class PublicationSerializer(ModelSerializer):
    pulp_href = DetailIdentityField(view_name_pattern=r"publications(-.*/.*)-detail")
    repository_version = RepositoryVersionRelatedField(required=False)
    repository = DetailRelatedField(
        help_text=_("A URI of the repository to be published."),
        required=False,
        label=_("Repository"),
        view_name_pattern=r"repositories(-.*/.*)?-detail",
        queryset=models.Repository.objects.all(),
    )

    def validate(self, data):
        data = super().validate(data)

        repository = data.pop("repository", None)  # not an actual field on publication
        repository_version = data.get("repository_version")
        checkpoint = data.get("checkpoint", None)
        if not repository and not repository_version:
            raise serializers.ValidationError(
                _("Either the 'repository' or 'repository_version' need to be specified")
            )
        elif not repository and repository_version:
            validate_repo_and_remote(
                repository_version.repository,
                "repository_version",
                repository_version=repository_version,
            )
            if checkpoint:
                raise serializers.ValidationError(
                    _("'checkpoint' may only be used with 'repository'")
                )
            return data
        elif repository and not repository_version:
            validate_repo_and_remote(repository, "repository")
            if not repository.versioned and checkpoint:
                raise serializers.ValidationError(
                    {"checkpoint": _("Not supported for unversioned repositories.")}
                )
            # For an unversioned repository this is its RepositoryMembership
            version = repository.latest_version()
            if version:
                new_data = {"repository_version": version}
                new_data.update(data)
                return new_data
            else:
                raise serializers.ValidationError(
                    detail=_("Repository has no version available to create Publication from")
                )
        raise serializers.ValidationError(
            _("Either the 'repository' or 'repository_version' need to be specified but not both.")
        )

    class Meta:
        abstract = True
        model = models.Publication
        fields = ModelSerializer.Meta.fields + ("repository_version", "repository")


class ContentGuardSerializer(ModelSerializer):
    """
    Base class for content guard serializers.
    """

    pulp_href = DetailIdentityField(view_name_pattern=r"contentguards(-.*/.*)-detail")

    name = serializers.CharField(
        help_text=_("The unique name."),
        validators=[DomainUniqueValidator(queryset=models.ContentGuard.objects.all())],
    )
    description = serializers.CharField(
        help_text=_("An optional description."), allow_null=True, required=False
    )

    class Meta:
        model = models.ContentGuard
        fields = ModelSerializer.Meta.fields + ("name", "description")


class RBACContentGuardSerializer(ContentGuardSerializer):
    users = serializers.SerializerMethodField()
    groups = serializers.SerializerMethodField()

    @extend_schema_field(GroupUserSerializer(many=True))
    def get_users(self, obj):
        """Finds all the users with this object's download permission."""
        users = get_users_with_perms(
            obj, with_group_users=False, only_with_perms_in=["download_rbaccontentguard"]
        )
        return GroupUserSerializer(users, many=True, context=self.context).data

    @extend_schema_field(GroupSerializer(many=True))
    def get_groups(self, obj):
        """Finds all the groups with this object's download permission."""
        groups = get_groups_with_perms(obj, attach_perms=True)
        return GroupSerializer(
            (group for group, perms in groups.items() if "download_rbaccontentguard" in perms),
            many=True,
            context=self.context,
        ).data

    class Meta:
        model = models.RBACContentGuard
        fields = ContentGuardSerializer.Meta.fields + ("users", "groups")


class CompositeContentGuardSerializer(ContentGuardSerializer, GetOrCreateSerializerMixin):
    guards = DetailRelatedField(
        many=True,
        required=False,
        help_text=_("List of ContentGuards to ask for access-permission."),
        view_name_pattern=r"contentguards(-.*/.*)?-detail",
        queryset=models.ContentGuard.objects.all(),
        allow_null=True,
    )

    class Meta:
        model = models.CompositeContentGuard
        fields = ContentGuardSerializer.Meta.fields + ("guards",)


class RBACContentGuardPermissionSerializer(serializers.Serializer):
    usernames = serializers.ListField(default=[])
    groupnames = serializers.ListField(default=[])


class ContentRedirectContentGuardSerializer(ContentGuardSerializer, GetOrCreateSerializerMixin):
    """
    A serializer for ContentRedirectContentGuard.
    """

    class Meta(ContentGuardSerializer.Meta):
        model = models.ContentRedirectContentGuard


class HeaderContentGuardSerializer(ContentGuardSerializer, GetOrCreateSerializerMixin):
    """
    A serializer for HeaderContentGuard.
    """

    header_name = serializers.CharField(help_text=_("The header name the guard will check on."))
    header_value = serializers.CharField(help_text=_("The value that will authorize the request."))
    jq_filter = serializers.CharField(
        help_text=_(
            (
                "A simple dotted path (e.g. .a.b.c) used to extract the value from the "
                "Base64 decoded JSON header. If jq_filter is not set, the header value "
                "is only Base64 decoded and checked as an explicit string match."
            )
        ),
        allow_null=True,
        required=False,
    )

    def validate_jq_filter(self, value):
        if (
            value is not None
            and not settings.ALLOW_INSECURE_HEADER_CONTENT_GUARD_JQ_PROCESSING_AND_FORFEIT_ALL_COMMUNITY_SUPPORT
        ):  # noqa
            RegexValidator(r"(?:\.\w+)+", re.ASCII)(value)
        return value

    class Meta(ContentGuardSerializer.Meta):
        model = models.HeaderContentGuard
        fields = ContentGuardSerializer.Meta.fields + ("header_name", "header_value", "jq_filter")


class EnvVarHeaderContentGuardSerializer(ContentGuardSerializer, GetOrCreateSerializerMixin):
    """
    A serializer for EnvVarHeaderContentGuard.

    The guard expects the request header named ``header_name`` to carry a Base64-encoded
    UTF-8 representation of the secret. The plaintext secret is read from ``env_var`` on
    the server at request time and is never stored in or returned by the API.
    """

    header_name = serializers.CharField(help_text=_("The header name the guard will check on."))
    env_var = serializers.CharField(
        help_text=_(
            "Name of a content-app environment variable holding the expected secret "
            "(plaintext UTF-8). Must be listed in ENVVAR_HEADER_CONTENT_GUARD_ALLOWED_VARS. "
            "The request header must send that value Base64-encoded. "
            "The value is never stored in or returned by the API."
        ),
    )

    def validate_env_var(self, value):
        if value not in settings.ENVVAR_HEADER_CONTENT_GUARD_ALLOWED_VARS:
            raise serializers.ValidationError(
                _(
                    "Environment variable '{}' is not in ENVVAR_HEADER_CONTENT_GUARD_ALLOWED_VARS."
                ).format(value)
            )
        return value

    class Meta(ContentGuardSerializer.Meta):
        model = models.EnvVarHeaderContentGuard
        fields = ContentGuardSerializer.Meta.fields + ("header_name", "env_var")


class DistributionSerializer(ModelSerializer):
    """
    The Serializer for the Distribution model.

    The serializer deliberately omits the `publication` field due to not all plugins using
    publications. To include the `publication` field, plugins should define it::

      publication = DetailRelatedField(
          required=False,
          help_text=_("Publication to be served"),
          view_name_pattern=r"publications(-.*/.*)?-detail",
          queryset=models.Publication.objects.exclude(complete=False),
          allow_null=True,
      )

    The serializer also omits the `remote` field, which is used for pull-through caching
    and only by plugins which use publications. Plugins implementing pull-through caching
    should define the field in their derived serializer class like this::

      remote = DetailRelatedField(
          required=False,
          help_text=_('Remote that can be used to fetch content when using pull-through caching.'),
          queryset=models.Remote.objects.all(),
          allow_null=True
      )

    """

    pulp_href = DetailIdentityField(view_name_pattern=r"distributions(-.*/.*)-detail")
    pulp_labels = serializers.HStoreField(required=False, validators=[pulp_labels_validator])

    base_path = RelativePathField(
        help_text=_(
            'The base (relative) path component of the published url. Avoid paths that \
                    overlap with other distribution base paths (e.g. "foo" and "foo/bar")'
        ),
        validators=[DomainUniqueValidator(queryset=models.Distribution.objects.all())],
    )
    base_url = BaseURLField(
        source="*",
        read_only=True,
        help_text=_("The URL for accessing the publication as defined by this distribution."),
    )
    content_guard = DetailRelatedField(
        required=False,
        help_text=_("An optional content-guard."),
        view_name_pattern=r"contentguards(-.*/.*)?-detail",
        queryset=models.ContentGuard.objects.all(),
        allow_null=True,
    )
    content_guard_prn = serializers.SerializerMethodField(
        help_text=_("The Pulp Resource Name (PRN) of the associated optional content guard."),
    )
    name = serializers.CharField(
        help_text=_("A unique name. Ex, `rawhide` and `stable`."),
        validators=[DomainUniqueValidator(queryset=models.Distribution.objects.all())],
    )
    repository = DetailRelatedField(
        required=False,
        help_text=_("The latest RepositoryVersion for this Repository will be served."),
        view_name_pattern=r"repositories(-.*/.*)?-detail",
        queryset=models.Repository.objects.all(),
        allow_null=True,
    )
    repository_version = RepositoryVersionRelatedField(
        required=False, help_text=_("RepositoryVersion to be served"), allow_null=True
    )
    hidden = serializers.BooleanField(
        default=False, help_text=_("Whether this distribution should be shown in the content app.")
    )
    no_content_change_since = serializers.SerializerMethodField(
        help_text=_(
            "Timestamp since when the distributed content served by this distribution has "
            "not changed. If equals to `null`, no guarantee is provided about content changes."
        )
    )

    class Meta:
        model = models.Distribution
        fields = ModelSerializer.Meta.fields + (
            "base_path",
            "base_url",
            "content_guard",
            "content_guard_prn",
            "no_content_change_since",
            "hidden",
            "pulp_labels",
            "name",
            "repository",
            "repository_version",
        )

    def validate_base_path(self, path):
        # look for any base paths nested in path
        search = path.split("/")[0]
        q = Q(base_path=search)
        for subdir in path.split("/")[1:]:
            search = "/".join((search, subdir))
            q |= Q(base_path=search)

        # look for any base paths that nest path
        q |= Q(base_path__startswith=f"{path}/")
        qs = models.Distribution.objects.filter(q & Q(pulp_domain=get_domain()))

        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)

        if qs.exists():
            raise serializers.ValidationError(
                detail={"base_path": _("Overlaps with an existing distribution.")},
            )

        return path

    def validate(self, data):
        super().validate(data)

        repository_provided = data.get(
            "repository", (self.partial and self.instance.repository) or None
        )
        repository_version_provided = data.get(
            "repository_version", (self.partial and self.instance.repository_version) or None
        )
        publication_provided = data.get(
            "publication", (self.partial and self.instance.publication) or None
        )

        checkpoint = data.get("checkpoint", (self.partial and self.instance.checkpoint) or None)

        if publication_provided and repository_version_provided:
            raise serializers.ValidationError(
                _(
                    "Only one of the attributes 'publication' and 'repository_version' "
                    "may be used simultaneously."
                )
            )
        elif repository_provided and repository_version_provided:
            raise serializers.ValidationError(
                _(
                    "Only one of the attributes 'repository' and 'repository_version' "
                    "may be used simultaneously."
                )
            )

        elif repository_provided and publication_provided:
            raise serializers.ValidationError(
                _(
                    "Only one of the attributes 'repository' and 'publication' "
                    "may be used simultaneously."
                )
            )
        elif checkpoint and (
            not repository_provided or publication_provided or repository_version_provided
        ):
            raise serializers.ValidationError(
                _("The 'checkpoint' attribute may only be used with the 'repository' attribute.")
            )
        elif checkpoint and not repository_provided.versioned:
            raise serializers.ValidationError(
                _("The 'checkpoint' attribute is not supported for unversioned repositories.")
            )

        # Validate that repository and its remote are of a compatible type
        if repository_provided:
            validate_repo_and_remote(repository_provided, "repository")

        if repository_version_provided:
            validate_repo_and_remote(
                repository_version_provided.repository,
                "repository_version",
                repository_version=repository_version_provided,
            )

        if publication_provided and publication_provided.repository:
            validate_repo_and_remote(
                publication_provided.repository,
                "publication",
                publication=publication_provided,
            )

        if publication_provided and publication_provided.repository_version:
            validate_repo_and_remote(
                publication_provided.repository_version.repository,
                "publication",
                publication=publication_provided,
                repository_version=publication_provided.repository_version,
            )

        return data

    def get_content_guard_prn(self, obj):
        return get_prn(obj.content_guard) if obj.content_guard else None

    def get_no_content_change_since(self, obj):
        publication = obj.publication
        repo_version = obj.repository_version

        if publication or (repo_version and not obj.SERVE_FROM_PUBLICATION):
            return obj.pulp_last_updated
        else:
            return None


class ArtifactDistributionSerializer(DistributionSerializer):
    """
    A serializer for ArtifactDistribution.
    """

    class Meta:
        model = models.ArtifactDistribution
        fields = tuple(f for f in DistributionSerializer.Meta.fields if f != "repository")


def validate_repo_and_remote(repository, field, **kwargs):
    """
    Validate that a repository has a remote of a compatible type.

    Args:
        repository: repository to check
        field: serializer field to use in the error message
        **kwargs: additional data for the error message (repository_version or publication)

    Returns:
        None or ValidationError
    """
    if not (repository or field):
        raise serializers.ValidationError("Both 'repository' and 'field' must be provided.")

    detail_repo = repository.cast()
    if detail_repo.remote and type(detail_repo.remote.cast()) not in detail_repo.REMOTE_TYPES:
        repository_version = kwargs.pop("repository_version", None)
        publication = kwargs.pop("publication", None)

        if repository_version and publication:
            msg_template = _(
                "Type for Remote '{remote}' does not match Repository '{repository}' "
                "from RepositoryVersion '{repository_version}' from Publication '{publication}'."
            )
        elif repository_version:
            msg_template = _(
                "Type for Remote '{remote}' does not match Repository '{repository}' "
                "from RepositoryVersion '{repository_version}'."
            )
        elif publication:
            msg_template = _(
                "Type for Remote '{remote}' does not match Repository '{repository}' "
                "from Publication '{publication}'."
            )
        else:
            msg_template = _("Type for Remote '{remote}' does not match Repository '{repository}'.")

        raise serializers.ValidationError(
            {
                field: msg_template.format(
                    remote=get_prn(repository.remote),
                    repository=get_prn(repository),
                    repository_version=get_prn(repository_version) if repository_version else "",
                    publication=get_prn(publication) if publication else "",
                )
            }
        )
