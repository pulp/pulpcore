import os
from gettext import gettext as _
from urllib.parse import urlparse

from django.conf import settings
from rest_framework import fields, serializers
from rest_framework_nested.serializers import NestedHyperlinkedModelSerializer

from pulpcore.app import models
from pulpcore.app.serializers import (
    DetailIdentityField,
    DetailRelatedField,
    DomainUniqueValidator,
    HiddenFieldsMixin,
    LatestVersionField,
    ModelSerializer,
    RepositoryVersionIdentityField,
    RepositoryVersionRelatedField,
    RepositoryVersionsIdentityFromRepositoryField,
    ValidateFieldsMixin,
    pulp_labels_validator,
)
from pulpcore.app.serializers.base import RemoteNetworkConfigSerializer
from pulpcore.app.util import extract_pk, get_prn, raise_for_unknown_content_units, reverse


class RepositorySerializer(ModelSerializer):
    pulp_href = DetailIdentityField(view_name_pattern=r"repositories(-.*/.*)-detail")
    pulp_labels = serializers.HStoreField(required=False, validators=[pulp_labels_validator])
    versions_href = RepositoryVersionsIdentityFromRepositoryField()
    latest_version_href = LatestVersionField()
    name = serializers.CharField(
        help_text=_("A unique name for this repository."),
        validators=[DomainUniqueValidator(queryset=models.Repository.objects.all())],
    )
    description = serializers.CharField(
        help_text=_("An optional description."), required=False, allow_null=True
    )
    retain_repo_versions = serializers.IntegerField(
        help_text=_(
            "Retain X versions of the repository. Default is null which retains all versions."
        ),
        allow_null=True,
        required=False,
        min_value=1,
    )
    retain_checkpoints = serializers.IntegerField(
        help_text=_(
            "Retain X checkpoint publications for the repository. "
            "Default is null which retains all checkpoints."
        ),
        allow_null=True,
        required=False,
        min_value=1,
    )
    staging_enabled = serializers.BooleanField(
        help_text=_("Whether content can be staged in this repository."), required=False
    )
    staging_autocommit = serializers.BooleanField(
        help_text=_("Whether staged content is committed on a schedule."), required=False
    )
    remote = DetailRelatedField(
        help_text=_("An optional remote to use by default when syncing."),
        view_name_pattern=r"remotes(-.*/.*)-detail",
        queryset=models.Remote.objects.all(),
        required=False,
        allow_null=True,
    )

    def validate_remote(self, value):
        if value and type(value) not in self.Meta.model.REMOTE_TYPES:
            raise serializers.ValidationError(
                detail=_("Type for Remote '{}' does not match Repository.").format(value.name)
            )

        return value

    def validate(self, data):
        data = super().validate(data)
        # Only plugins that support unversioned repositories expose the versioned field
        versioned = data.get("versioned", self.instance.versioned if self.instance else True)
        if not versioned:
            # Without versions, there is nothing to retain; checkpoints are not implemented yet
            for field in ("retain_repo_versions", "retain_checkpoints"):
                if data.get(field):
                    raise serializers.ValidationError(
                        {field: _("Not supported for unversioned repositories.")}
                    )
        return data

    class Meta:
        model = models.Repository
        fields = ModelSerializer.Meta.fields + (
            "versions_href",
            "pulp_labels",
            "latest_version_href",
            "name",
            "description",
            "retain_repo_versions",
            "retain_checkpoints",
            "staging_enabled",
            "staging_autocommit",
            "remote",
        )


class RemoteSerializer(ModelSerializer, RemoteNetworkConfigSerializer, HiddenFieldsMixin):
    """
    Every remote defined by a plugin should have a Remote serializer that inherits from this
    class. Please import from `pulpcore.plugin.serializers` rather than from this module directly.
    """

    pulp_href = DetailIdentityField(view_name_pattern=r"remotes(-.*/.*)-detail")
    pulp_labels = serializers.HStoreField(required=False, validators=[pulp_labels_validator])
    name = serializers.CharField(
        help_text=_("A unique name for this remote."),
        validators=[DomainUniqueValidator(queryset=models.Remote.objects.all())],
    )
    url = serializers.CharField(help_text="The URL of an external content source.")
    pulp_last_updated = serializers.DateTimeField(
        help_text="Timestamp of the most recent update of the remote.", read_only=True
    )

    policy = serializers.ChoiceField(
        help_text="The policy to use when downloading content.",
        choices=(
            (
                models.Remote.IMMEDIATE,
                "When syncing, download all metadata and content now.",
            ),
        ),
        default=models.Remote.IMMEDIATE,
    )

    def validate_url(self, url):
        """
        Check if the 'url' is a `file://` path, and if so, ensure it's an ALLOWED_IMPORT_PATH.

        The ALLOWED_IMPORT_PATH is specified as a Pulp setting.

        Args:
            url: The user-provided value for 'url' to be validated.

        Raises:
            ValidationError: When the url starts with `file://`, but is not a subfolder of a path in
                the ALLOWED_IMPORT_PATH setting.

        Returns:
            The validated value.
        """
        parsed_url = urlparse(url)
        if parsed_url.username or parsed_url.password:
            raise serializers.ValidationError(
                _(
                    "The remote url contains username or password. Please use remote username or "
                    "password instead."
                )
            )

        if parsed_url.scheme == "file":
            user_path = parsed_url.path
            if not os.path.isabs(user_path):
                raise serializers.ValidationError(
                    _("The path '{}' needs to be an absolute pathname.").format(user_path)
                )
            if user_path.rstrip("/") != os.path.normpath(user_path):
                raise serializers.ValidationError(_("The path '{}' is not normalized."))

            user_provided_realpath = os.path.realpath(user_path)

            if not any(
                user_provided_realpath.startswith(allowed_path)
                for allowed_path in settings.ALLOWED_IMPORT_PATHS
            ):
                raise serializers.ValidationError(
                    _("The path '{}' does not start with any of the allowed import paths").format(
                        user_path
                    )
                )

        return url

    class Meta:
        abstract = True
        model = models.Remote
        fields = (
            ModelSerializer.Meta.fields
            + (
                "name",
                "url",
                "pulp_labels",
                "pulp_last_updated",
                "policy",
                "hidden_fields",
            )
            + tuple(RemoteNetworkConfigSerializer().get_fields().keys())
        )


class GenericRemoteSerializer(RemoteSerializer):
    policy = serializers.ChoiceField(
        help_text="The policy to use when downloading content.",
        choices=models.Remote.POLICY_CHOICES,
        default=models.Remote.IMMEDIATE,
    )


class RepositorySyncURLSerializer(ValidateFieldsMixin, serializers.Serializer):
    remote = DetailRelatedField(
        required=False,
        view_name_pattern=r"remotes(-.*/.*)-detail",
        queryset=models.Remote.objects.all(),
        help_text=_("A remote to sync from. This will override a remote set on repository."),
    )

    mirror = fields.BooleanField(
        required=False,
        default=False,
        help_text=_(
            "If `True`, synchronization will remove all content that is not present in "
            "the remote repository. If `False`, sync will be additive only."
        ),
    )

    def validate(self, data):
        data = super().validate(data)
        repository = None
        if "repository_pk" in self.context:
            repository = models.Repository.objects.get(pk=self.context["repository_pk"])
        remote = data.get("remote", None) or getattr(repository, "remote", None)

        if not remote:
            raise serializers.ValidationError(
                {"remote": _("This field is required since a remote is not set on the repository.")}
            )
        if repository and type(remote.cast()) not in repository.cast().REMOTE_TYPES:
            raise serializers.ValidationError(
                {
                    "remote": _("Type for Remote '{}' does not match Repository '{}'.").format(
                        get_prn(remote), get_prn(repository)
                    )
                }
            )
        self.check_cross_domains({"repository": repository, "remote": remote})
        return data


class ContentSummarySerializer(serializers.Serializer):
    """
    Serializer for the RepositoryVersion content summary
    """

    def to_representation(self, obj):
        """
        The summary of contained content.

        Returns:
            dict: The dictionary has the following format.::

                {
                    'added': {<pulp_type>: {'count': <count>, 'href': <href>},
                    'removed': {<pulp_type>: {'count': <count>, 'href': <href>},
                    'present': {<pulp_type>: {'count': <count>, 'href': <href>},
                }

        """
        to_return = {"added": {}, "removed": {}, "present": {}}
        request = self.context.get("request")
        for count_detail in obj.counts.all():
            count_type = count_detail.get_count_type_display()
            item_dict = {
                "count": count_detail.count,
                "href": count_detail.get_content_href(request=request),
            }
            to_return[count_type][count_detail.content_type] = item_dict

        return to_return

    def to_internal_value(self, data):
        """
        Setting the internal value.
        """
        return {
            self.added: data["added"],
            self.removed: data["removed"],
            self.present: data["present"],
        }

    added = serializers.DictField(child=serializers.DictField())

    removed = serializers.DictField(child=serializers.DictField())

    present = serializers.DictField(child=serializers.DictField())


class RepositoryVersionSerializer(ModelSerializer, NestedHyperlinkedModelSerializer):
    pulp_href = RepositoryVersionIdentityField()
    number = serializers.IntegerField(read_only=True)
    repository = DetailRelatedField(
        view_name_pattern=r"repositories(-.*/.*)?-detail",
        read_only=True,
    )
    base_version = RepositoryVersionRelatedField(
        required=False,
        help_text=_(
            "A repository version whose content was used as the initial set of content "
            "for this repository version"
        ),
    )
    content_summary = ContentSummarySerializer(
        help_text=_(
            "Various count summaries of the content in the version and the HREF to view them."
        ),
        source="*",
        read_only=True,
    )
    vuln_report = serializers.SerializerMethodField(
        read_only=True,
    )

    def get_vuln_report(self, object):
        return f"{reverse('vuln_report-list')}?repo_versions={get_prn(object)}"

    class Meta:
        model = models.RepositoryVersion
        fields = ModelSerializer.Meta.fields + (
            "pulp_href",
            "number",
            "repository",
            "base_version",
            "content_summary",
            "vuln_report",
        )


class RepositoryAddRemoveContentSerializer(ModelSerializer, NestedHyperlinkedModelSerializer):
    add_content_units = serializers.ListField(
        help_text=_(
            "A list of content units to add to a new repository version. This content is "
            "added after remove_content_units are removed."
        ),
        child=serializers.CharField(error_messages={"invalid": "Not a valid URI of a resource."}),
        required=False,
    )
    remove_content_units = serializers.ListField(
        help_text=_(
            "A list of content units to remove from the latest repository version. "
            "You may also specify '*' as an entry to remove all content. This content is "
            "removed before add_content_units are added."
        ),
        child=serializers.CharField(error_messages={"invalid": "Not a valid URI of a resource."}),
        required=False,
    )
    base_version = RepositoryVersionRelatedField(
        required=False,
        help_text=_(
            "A repository version whose content will be used as the initial set of content "
            "for the new repository version"
        ),
    )
    overwrite = serializers.BooleanField(
        required=False,
        default=True,
        help_text=_(
            "When set to true, existing content in the repository with the same unique key "
            "will be silently overwritten. When set to false, the task will fail if content "
            "would be overwritten. Defaults to true."
        ),
    )

    def validate_add_content_units(self, value):
        add_content_units = {}

        for url in value:
            add_content_units[extract_pk(url)] = url

        content_units_pks = set(add_content_units.keys())
        existing_content_units = models.Content.objects.filter(pk__in=content_units_pks)
        existing_content_units.touch()

        raise_for_unknown_content_units(existing_content_units, add_content_units)

        return list(add_content_units.keys())

    def validate_remove_content_units(self, value):
        remove_content_units = {}

        if "*" in value:
            if len(value) > 1:
                raise serializers.ValidationError("Cannot supply content units and '*'.")
            else:
                return ["*"]
        else:
            for url in value:
                remove_content_units[extract_pk(url)] = url
            content_units_pks = set(remove_content_units.keys())
            existing_content_units = models.Content.objects.filter(pk__in=content_units_pks)
            raise_for_unknown_content_units(existing_content_units, remove_content_units)
            return list(remove_content_units.keys())

    class Meta:
        model = models.RepositoryVersion
        fields = ["add_content_units", "remove_content_units", "base_version", "overwrite"]
