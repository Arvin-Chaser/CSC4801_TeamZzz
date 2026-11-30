from html.parser import HTMLParser

import pytest

from recruiting.seed import DEMO_PASSWORD


class PostForms(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms = []
        self.tokens = None
        self.feed(html)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "form" and attrs.get("method", "").lower() == "post":
            self.tokens = []
            self.forms.append((attrs.get("action"), self.tokens))
        if tag == "input" and self.tokens is not None and attrs.get("name") == "csrf_token":
            assert attrs.get("type") == "hidden"
            self.tokens.append(attrs.get("value"))

    def handle_endtag(self, tag):
        if tag == "form":
            self.tokens = None


def _session(client):
    with client.session_transaction() as session:
        return dict(session)


def _login(client, username, **kwargs):
    response = client.post(
        "/auth/login",
        data={"username": username, "password": DEMO_PASSWORD},
        **kwargs,
    )
    assert response.status_code == 302
    return _session(client)["_csrf_token"]


def _forms(client, path):
    response = client.get(path)
    assert response.status_code == 200
    return PostForms(response.get_data(as_text=True)).forms


def test_every_rendered_post_form_has_the_session_token(app, ids):
    pages_by_user = {
        "bob": {
            "/candidate/": set(),
            "/candidate/search": set(),
            "/candidate/profile": {None},
            "/candidate/resume/{bob}": {None},
            "/candidate/jobs/{open_role}": {
                "/candidate/jobs/{open_role}/apply",
                "/candidate/jobs/{open_role}/ai-insight",
            },
            "/candidate/applications": set(),
            "/candidate/applications/{bob_backend}": {
                "/candidate/applications/{bob_backend}/book/1",
            },
        },
        "acme": {
            "/employer/": {
                "/employer/jobs/{backend}/delete",
                "/employer/slots",
                "/employer/slots/1/delete",
                "/employer/slots/2/delete",
            },
            "/employer/company": {None},
            "/employer/jobs/new": {None},
            "/employer/jobs/{backend}/edit": {None},
            "/employer/jobs/{backend}/applicants": {
                f"/employer/applications/{ids[key]}/{action}"
                for key in ("alice_backend", "bob_backend", "carol_backend", "dave_backend")
                for action in ("status", "ai-insight")
            },
        },
    }
    for username, pages in pages_by_user.items():
        client = app.test_client()
        token = _login(client, username)
        for path, expected_actions in pages.items():
            forms = _forms(client, path.format(**ids))
            assert {action for action, _ in forms} == {"/auth/logout"} | {
                action.format(**ids) if action is not None else None for action in expected_actions
            }
            assert all(tokens == [token] for _, tokens in forms), path


@pytest.mark.parametrize(
    ("username", "path", "data"),
    [
        ("bob", "/candidate/profile", {"display_name": "Changed", "skills": "Rust"}),
        ("bob", "/candidate/resume/{bob}", {"resume_text": "Changed"}),
        ("bob", "/candidate/jobs/{open_role}/apply", {}),
        ("bob", "/candidate/applications/{bob_backend}/book/1", {}),
        ("acme", "/employer/company", {"company_name": "Changed", "description": "Changed"}),
        ("acme", "/employer/jobs/new", {"title": "Changed", "description": "Changed"}),
        ("acme", "/employer/jobs/{backend}/edit", {"title": "Changed", "description": "Changed"}),
        ("beta", "/employer/jobs/{data_platform}/delete", {}),
        ("acme", "/employer/applications/{bob_backend}/status", {"status": "Accepted"}),
        ("acme", "/employer/slots", {
            "job_id": "{backend}", "start_at": "2099-01-03T10:00", "end_at": "2099-01-03T10:30",
        }),
        ("acme", "/employer/slots/1/delete", {}),
        ("bob", "/auth/logout", {}),
        ("acme", "/auth/logout", {}),
    ],
)
def test_missing_token_rejects_writes_without_changing_database_or_session(
    app, db, ids, username, path, data
):
    client = app.test_client()
    _login(client, username)
    data_platform = db.execute("SELECT id FROM jobs WHERE title = 'Data Platform Engineer'").fetchone()
    route_ids = {**ids, "data_platform": data_platform["id"]}
    _assert_csrf_rejected(
        client, db, path.format(**route_ids),
        data={key: value.format(**route_ids) for key, value in data.items()},
    )


def _assert_csrf_rejected(client, db, path, method="POST", **kwargs):
    before_db = list(db.iterdump())
    before_session = _session(client)
    response = client.open(path, method=method, **kwargs)
    assert response.status_code == 403
    assert b"Invalid or missing CSRF token" in response.data
    assert "Set-Cookie" not in response.headers
    assert _session(client) == before_session
    assert list(db.iterdump()) == before_db


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_forged_and_cross_session_tokens_are_rejected(app, db, method):
    bob = app.test_client()
    bob_token = _login(bob, "bob")
    alice_token = _login(app.test_client(), "alice")
    assert bob_token != alice_token
    for token in ("forged-☃", alice_token):
        _assert_csrf_rejected(
            bob, db, "/candidate/profile", method=method,
            data={"csrf_token": token, "display_name": "Changed"},
        )


@pytest.mark.parametrize("old_token", [None, "", 123])
def test_legacy_session_can_get_a_token_after_a_rejected_write(app, db, old_token):
    client = app.test_client()
    _login(client, "bob")
    with client.session_transaction() as session:
        if old_token is None:
            session.pop("_csrf_token")
        else:
            session["_csrf_token"] = old_token
        session["_flashes"] = [("success", "Pending message")]
    _assert_csrf_rejected(client, db, "/candidate/profile")
    token = _session(client).get("_csrf_token")
    assert token == old_token
    forms = _forms(client, "/candidate/profile")
    token = _session(client)["_csrf_token"]
    assert isinstance(token, str) and token
    assert all(tokens == [token] for _, tokens in forms)


def test_real_form_and_header_tokens_persist_changes(app, db, ids):
    candidate = app.test_client()
    _login(candidate, "bob")
    token, = dict(_forms(candidate, "/candidate/profile"))[None]
    response = candidate.post(
        "/candidate/profile", data={"csrf_token": token, "display_name": "Updated Bob"},
    )
    assert response.status_code == 302
    profile = db.execute(
        "SELECT display_name FROM candidate_profiles WHERE user_id = ?", (ids["bob"],)
    ).fetchone()
    assert profile["display_name"] == "Updated Bob"

    employer = app.test_client()
    _login(employer, "acme")
    token, = dict(_forms(employer, "/employer/company"))[None]
    response = employer.post(
        "/employer/company",
        headers={"X-CSRF-Token": token},
        data={"company_name": "Updated Acme", "description": "Updated description"},
    )
    assert response.status_code == 302
    company = db.execute(
        "SELECT company_name FROM company_profiles WHERE user_id = ?", (ids["acme"],)
    ).fetchone()
    assert company["company_name"] == "Updated Acme"


def test_login_rotates_token_and_rejects_the_previous_token(app, db):
    client = app.test_client()
    anonymous_token, = dict(_forms(client, "/auth/login"))[None]
    assert _forms(client, "/auth/register") == [(None, [anonymous_token])]
    first_token = _login(client, "bob")
    second_token = _login(client, "bob", headers={"X-CSRF-Token": first_token})
    assert len({anonymous_token, first_token, second_token}) == 3
    _assert_csrf_rejected(client, db, "/auth/logout", headers={"X-CSRF-Token": first_token})
    assert client.post("/auth/logout", headers={"X-CSRF-Token": second_token}).status_code == 302
    assert _session(client) == {}


def test_authentication_and_role_precedence(app, db):
    client = app.test_client()
    before_db = list(db.iterdump())
    for path in ("/employer/slots", "/candidate/jobs/1/apply"):
        response = client.post(path)
        assert response.status_code == 302
        assert response.headers["Location"] == "/auth/login"
    assert list(db.iterdump()) == before_db

    token = _login(client, "bob")
    before_db = list(db.iterdump())
    response = client.post("/employer/slots", headers={"X-CSRF-Token": token})
    assert response.status_code == 403
    assert b"Employer role required" in response.data
    assert list(db.iterdump()) == before_db
