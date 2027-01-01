"""
Regression tests for "user logs in and is presented as someone else" (#241).

Flask saves the session by writing ``Set-Cookie`` onto the response object. If
a view returns a *cached* Response (e.g. one built inside an ``lru_cache``d
function), every visitor's session cookie piles up on it, and is then sent to
whoever requests that URL next.
"""
import io
import json
import time
from unittest import mock

import pytest
import requests

ISSUER = "https://sso.example.test/auth/realms/csh"


class FakeMember:
    """Member with no LDAP photo, so /image/<uid> falls through to gravatar."""

    def __init__(self, uid):
        self.uid = uid

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return None

    def get(self, _key):
        return []


def fake_discovery(_self, _method, url, **_kwargs):
    response = requests.Response()
    response.status_code = 200
    response.url = url
    response.headers["content-type"] = "application/json"
    response.raw = io.BytesIO(json.dumps({
        "issuer": ISSUER,
        "authorization_endpoint": ISSUER + "/auth",
        "token_endpoint": ISSUER + "/token",
        "userinfo_endpoint": ISSUER + "/userinfo",
        "jwks_uri": ISSUER + "/certs",
        "response_types_supported": ["code"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": ["RS256"],
    }).encode())
    return response


@pytest.fixture(scope="module", name="app")
def fixture_app():
    env = {"PROFILES_OIDC_ISSUER": ISSUER, "SECRET_KEY": "test",
           "PROFILES_SERVER_NAME": "localhost",
           "PROFILES_OIDC_CLIENT_SECRET": "test"}
    with mock.patch.dict("os.environ", env), \
            mock.patch("csh_ldap.CSHLDAP") as cshldap, \
            mock.patch("requests.Session.request", fake_discovery):
        cshldap.return_value.get_member.side_effect = \
            lambda val, uid=False: FakeMember(val)
        import profiles  # pylint: disable=import-outside-toplevel
        yield profiles.app


@pytest.fixture(autouse=True)
def fixture_no_network(app):  # pylint: disable=unused-argument
    from profiles.ldap import get_image  # pylint: disable=import-outside-toplevel
    get_image.cache_clear()
    gravatar = mock.MagicMock()
    gravatar.__enter__.return_value.getcode.return_value = 200
    with mock.patch("urllib.request.urlopen", return_value=gravatar), \
            mock.patch("profiles.utils.requests.get"):
        yield


def logged_in(app, uid):
    """A browser holding the session flask-pyoidc creates after a login."""
    client = app.test_client()
    with client.session_transaction() as session:
        session.permanent = True
        session["current_provider"] = "default"
        session["last_authenticated"] = int(time.time())
        session["userinfo"] = {"sub": uid, "preferred_username": uid}
    return client


def whoami(client):
    """uid the server believes this browser is, or None if not logged in."""
    location = client.get("/").headers["Location"]
    return location.rsplit("/", 1)[1] if location.startswith("/user/") else None


def session_cookies(response):
    return [c for c in response.headers.getlist("Set-Cookie")
            if c.startswith("session=")]


def test_logged_out_visitor_does_not_become_previous_visitor(app):
    alice, visitor = logged_in(app, "alice"), app.test_client()
    assert alice.get("/image/carol").status_code == 302

    visitor.get("/image/carol")

    assert whoami(visitor) is None


def test_visitor_mid_login_does_not_become_previous_visitor(app):
    alice, bob = logged_in(app, "alice"), app.test_client()
    assert "sso.example.test" in bob.get("/").headers["Location"]
    alice.get("/image/carol")

    bob.get("/image/carol")

    assert whoami(bob) is None


def test_logged_in_visitor_only_receives_their_own_session(app):
    alice, bob = logged_in(app, "alice"), logged_in(app, "bob")
    alice.get("/image/carol")

    response = bob.get("/image/carol")

    assert len(session_cookies(response)) == 1
    assert whoami(bob) == "bob"


def test_image_headers_do_not_grow(app):
    """The same bug added a Set-Cookie per request, a likely cause of the 502s."""
    client = logged_in(app, "alice")
    sizes = {len(client.get("/image/carol").headers.getlist("Set-Cookie"))
             for _ in range(20)}
    assert sizes == {1}
