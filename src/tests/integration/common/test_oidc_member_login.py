from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from byro.common import oidc
from byro.common.views import oidc_redirect_uri


@override_settings(SITE_URL="https://byro.example.org")
def test_oidc_redirect_uri_uses_site_url():
    # Must be built from SITE_URL (https), not the incoming request scheme.
    assert oidc_redirect_uri() == "https://byro.example.org/oidc/callback/"


# --- oidc.get_or_create_user: group check ------------------------------------


@pytest.mark.django_db
@override_settings(OIDC_STAFF_GROUP="admins", OIDC_SUPERUSER_GROUP="")
def test_user_outside_the_staff_group_raises_group_error():
    with pytest.raises(oidc.OIDCGroupError):
        oidc.get_or_create_user(
            {"preferred_username": "joe", "groups": ["users"], "preferred_username": "joe"}, "access-token"
        )


@pytest.mark.django_db
@override_settings(OIDC_STAFF_GROUP="admins", OIDC_SUPERUSER_GROUP="")
def test_group_error_is_an_oidc_error():
    assert issubclass(oidc.OIDCGroupError, oidc.OIDCError)


@pytest.mark.django_db
@override_settings(
    OIDC_STAFF_GROUP="", OIDC_SUPERUSER_GROUP="", OIDC_AUTO_CREATE_ACCOUNT=True
)
def test_without_staff_group_everybody_may_sign_in():
    user = oidc.get_or_create_user({"preferred_username": "joe"}, "access-token")
    assert user.username == "joe"


# --- oidc.get_verified_email --------------------------------------------------


def test_get_verified_email_from_claims():
    claims = {"email": "joe@hacker.space", "email_verified": True}
    assert oidc.get_verified_email(claims, "access-token") == "joe@hacker.space"


def test_get_verified_email_rejects_unverified():
    claims = {"email": "joe@hacker.space", "email_verified": False}
    with pytest.raises(oidc.OIDCError):
        oidc.get_verified_email(claims, "access-token")


def test_get_verified_email_requires_email():
    with patch.object(oidc, "get_userinfo", return_value={}):
        with pytest.raises(oidc.OIDCError):
            oidc.get_verified_email({}, "access-token")


def test_get_verified_email_falls_back_to_userinfo():
    userinfo = {"email": "joe@hacker.space", "email_verified": True}
    with patch.object(oidc, "get_userinfo", return_value=userinfo):
        assert oidc.get_verified_email({}, "access-token") == "joe@hacker.space"


# --- OIDCCallbackView redirect behaviour --------------------------------------


def _callback(client):
    session = client.session
    session["oidc_state"] = "state"
    session["oidc_nonce"] = "nonce"
    session.save()
    return client.get(
        reverse("common:oidc-callback"), {"state": "state", "code": "code"}
    )


@pytest.mark.django_db
@override_settings(
    OIDC_ISSUER_URL="https://issuer.example",
    OIDC_CLIENT_ID="client",
    OIDC_STAFF_GROUP="admins",
    OIDC_MEMBER_LOGIN=True,
)
@patch(
    "byro.common.views.exchange_code",
    return_value={"id_token": "tok", "access_token": "at"},
)
def test_callback_non_admin_redirects_to_memberpage(mock_exchange, member, client):
    claims = {"email": member.email, "email_verified": True, "groups": ["users"], "preferred_username": "joe"}
    with patch("byro.common.views.validate_id_token", return_value=claims):
        response = _callback(client)

    assert response.status_code == 302
    expected = reverse(
        "public:memberpage:member.dashboard",
        kwargs={"secret_token": member.profile_memberpage.secret_token},
    )
    assert response.url == expected
    # non-admin must not be logged into the office backend
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
@override_settings(
    OIDC_ISSUER_URL="https://issuer.example",
    OIDC_CLIENT_ID="client",
    OIDC_STAFF_GROUP="admins",
    OIDC_MEMBER_LOGIN=True,
)
@patch(
    "byro.common.views.exchange_code",
    return_value={"id_token": "tok", "access_token": "at"},
)
def test_callback_non_admin_shared_email_shows_selection(mock_exchange, member, client):
    from byro.members.models import Member

    other = Member.objects.create(email=member.email, name="Second Family Member")
    claims = {"email": member.email, "email_verified": True, "groups": ["users"], "preferred_username": "joe"}
    with patch("byro.common.views.validate_id_token", return_value=claims):
        response = _callback(client)

    content = response.content.decode()
    assert response.status_code == 200
    assert member.name in content
    assert other.name in content


@pytest.mark.django_db
@override_settings(
    OIDC_ISSUER_URL="https://issuer.example",
    OIDC_CLIENT_ID="client",
    OIDC_STAFF_GROUP="admins",
    OIDC_MEMBER_LOGIN=True,
)
@patch(
    "byro.common.views.exchange_code",
    return_value={"id_token": "tok", "access_token": "at"},
)
def test_callback_non_admin_unknown_email_shows_error(mock_exchange, client):
    claims = {
        "email": "stranger@example.com",
        "email_verified": True,
        "groups": ["users"],
        "preferred_username": "stranger",
    }
    with patch("byro.common.views.validate_id_token", return_value=claims):
        response = _callback(client)

    assert response.status_code == 302
    assert response.url == reverse("common:login")


@pytest.mark.django_db
@override_settings(
    OIDC_ISSUER_URL="https://issuer.example",
    OIDC_CLIENT_ID="client",
    OIDC_STAFF_GROUP="admins",
    OIDC_MEMBER_LOGIN=True,
    OIDC_AUTO_CREATE_ACCOUNT=True,
    OIDC_USERNAME_FIELD="preferred_username",
)
@patch(
    "byro.common.views.exchange_code",
    return_value={"id_token": "tok", "access_token": "at"},
)
def test_callback_admin_logs_into_office(mock_exchange, client):
    claims = {
        "email": "boss@hacker.space",
        "email_verified": True,
        "groups": ["admins"],
        "preferred_username": "boss",
    }
    with patch("byro.common.views.validate_id_token", return_value=claims):
        response = _callback(client)

    assert response.status_code == 302
    assert response.url == "/"
    assert "_auth_user_id" in client.session


@pytest.mark.django_db
@override_settings(
    OIDC_ISSUER_URL="https://issuer.example",
    OIDC_CLIENT_ID="client",
    OIDC_STAFF_GROUP="admins",
    OIDC_MEMBER_LOGIN=True,
    OIDC_AUTO_CREATE_ACCOUNT=True,
    OIDC_USERNAME_FIELD="preferred_username",
)
@patch(
    "byro.common.views.exchange_code",
    return_value={"id_token": "tok", "access_token": "at"},
)
def test_callback_non_admin_creates_no_account_with_auto_create(
    mock_exchange, member, client
):
    # With auto_create_account on, a user WITHOUT the admin group must not get a
    # local (admin) account created; they are routed to their member page.
    User = get_user_model()
    before = User.objects.count()
    claims = {
        "email": member.email,
        "email_verified": True,
        "groups": ["users"],
        "preferred_username": "not-an-admin",
    }
    with patch("byro.common.views.validate_id_token", return_value=claims):
        response = _callback(client)

    assert response.status_code == 302
    assert response.url == reverse(
        "public:memberpage:member.dashboard",
        kwargs={"secret_token": member.profile_memberpage.secret_token},
    )
    assert User.objects.count() == before
    assert not User.objects.filter(username="not-an-admin").exists()
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
@override_settings(
    OIDC_ISSUER_URL="https://issuer.example",
    OIDC_CLIENT_ID="client",
    OIDC_STAFF_GROUP="admins",
    OIDC_MEMBER_LOGIN=True,
    OIDC_AUTO_CREATE_ACCOUNT=True,
    OIDC_USERNAME_FIELD="preferred_username",
)
@patch(
    "byro.common.views.exchange_code",
    return_value={"id_token": "tok", "access_token": "at"},
)
def test_callback_admin_login_clears_stale_member_marker(mock_exchange, client):
    # A member marker from an earlier session (e.g. after impersonation) must not
    # survive a fresh admin login.
    session = client.session
    session["oidc_state"] = "state"
    session["oidc_nonce"] = "nonce"
    session["oidc_member_email"] = "old-member@example.com"
    session.save()
    claims = {
        "email": "boss@hacker.space",
        "email_verified": True,
        "groups": ["admins"],
        "preferred_username": "boss",
    }
    with patch("byro.common.views.validate_id_token", return_value=claims):
        response = client.get(
            reverse("common:oidc-callback"), {"state": "state", "code": "code"}
        )

    assert response.status_code == 302
    assert response.url == "/"
    assert "_auth_user_id" in client.session
    assert "oidc_member_email" not in client.session


@pytest.mark.django_db
@override_settings(
    OIDC_ISSUER_URL="https://issuer.example",
    OIDC_CLIENT_ID="client",
    OIDC_STAFF_GROUP="admins",
    OIDC_MEMBER_LOGIN=False,
    OIDC_AUTO_CREATE_ACCOUNT=True,
)
@patch(
    "byro.common.views.exchange_code",
    return_value={"id_token": "tok", "access_token": "at"},
)
def test_callback_outside_the_group_is_rejected_without_member_login(
    mock_exchange, member, client
):
    # The default: a user outside the staff group is turned away, as before
    # member_login existed. No member page, no member marker, no account.
    User = get_user_model()
    before = User.objects.count()
    claims = {
        "email": member.email,
        "email_verified": True,
        "groups": ["users"],
        "preferred_username": "joe",
    }
    with patch("byro.common.views.validate_id_token", return_value=claims):
        response = _callback(client)

    assert response.status_code == 302
    assert response.url == reverse("common:login")
    assert "oidc_member_email" not in client.session
    assert "_auth_user_id" not in client.session
    assert User.objects.count() == before
    messages = [str(m) for m in response.wsgi_request._messages]
    assert any("not a member of a group" in m for m in messages)


@pytest.mark.django_db
@override_settings(
    OIDC_ISSUER_URL="https://issuer.example",
    OIDC_CLIENT_ID="client",
    OIDC_STAFF_GROUP="admins",
    OIDC_MEMBER_LOGIN=True,
    OIDC_DISABLE_PASSWORD_LOGIN=True,
)
@patch(
    "byro.common.views.exchange_code",
    return_value={"id_token": "tok", "access_token": "at"},
)
def test_error_redirect_is_marked_with_password_login_disabled(mock_exchange, client):
    # Without the marker the login page would send the user straight back to
    # the identity provider.
    claims = {
        "email": "stranger@example.com",
        "email_verified": True,
        "groups": ["users"],
        "preferred_username": "stranger",
    }
    with patch("byro.common.views.validate_id_token", return_value=claims):
        response = _callback(client)

    assert response.url == reverse("common:login") + "?sso_error=1"
