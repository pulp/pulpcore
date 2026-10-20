import pytest

from pulpcore.app.models import Group
from pulpcore.app.models.access_policy import AutoAddObjPermsMixin
from pulpcore.app.util import get_url


@pytest.mark.parametrize(
    "content_type",
    (
        pytest.param("application/json"),
        pytest.param(
            "application/x-www-form-urlencoded",
            marks=pytest.mark.skip("Lookup does not work at all with this cotent type."),
        ),
        pytest.param(
            None,
        ),
    ),
)
class TestGroupUserViewSet:
    def test_create_allows_username_lookup(
        self, monkeypatch, db, django_user_model, admin_client, settings, content_type
    ):
        monkeypatch.setattr(
            AutoAddObjPermsMixin, "add_roles_for_object_creator", lambda self, roles: None
        )

        alice = django_user_model.objects.create(username="alice")
        bob = django_user_model.objects.create(username="bob")
        group = Group.objects.create(name="stargazers")

        group_href = get_url(group, domain="default")
        url = f"{group_href}users/"
        extra = {}
        if content_type is not None:
            extra["content_type"] = content_type
        response = admin_client.post(url, data={"username": "alice"}, **extra)

        assert response.status_code == 201
        assert response.json()["username"] == "alice"

        alice.refresh_from_db()
        bob.refresh_from_db()
        assert alice.groups.all()[0].name == "stargazers"
        assert len(bob.groups.all()) == 0

    def test_create_rejects_user_attribute_lookup_with_match(
        self, monkeypatch, db, django_user_model, admin_client, settings, content_type
    ):
        monkeypatch.setattr(
            AutoAddObjPermsMixin, "add_roles_for_object_creator", lambda self, roles: None
        )

        alice = django_user_model.objects.create(username="alice", first_name="Alice")
        bob = django_user_model.objects.create(username="bob")
        group = Group.objects.create(name="stargazers")

        group_href = get_url(group, domain="default")
        url = f"{group_href}users/"
        extra = {}
        if content_type is not None:
            extra["content_type"] = content_type
        response = admin_client.post(url, data={"first_name__startswith": "Ali"}, **extra)

        assert response.status_code == 400

        alice.refresh_from_db()
        bob.refresh_from_db()
        assert len(alice.groups.all()) == 0
        assert len(bob.groups.all()) == 0

    def test_create_rejects_user_attribute_lookup_with_no_match(
        self, monkeypatch, db, django_user_model, admin_client, settings, content_type
    ):
        monkeypatch.setattr(
            AutoAddObjPermsMixin, "add_roles_for_object_creator", lambda self, roles: None
        )

        alice = django_user_model.objects.create(username="alice", first_name="Alice")
        bob = django_user_model.objects.create(username="bob")
        group = Group.objects.create(name="stargazers")

        group_href = get_url(group, domain="default")
        url = f"{group_href}users/"
        extra = {}
        if content_type is not None:
            extra["content_type"] = content_type
        response = admin_client.post(url, data={"first_name__startswith": "Bob"}, **extra)

        assert response.status_code == 400

        alice.refresh_from_db()
        bob.refresh_from_db()
        assert len(alice.groups.all()) == 0
        assert len(bob.groups.all()) == 0
