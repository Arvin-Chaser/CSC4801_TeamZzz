import pytest

from recruiting.seed import DEMO_PASSWORD


def sign_in(client, username, csrf_token=None):
    response = client.post(
        "/auth/login",
        data={"username": username, "password": DEMO_PASSWORD, "csrf_token": csrf_token or ""},
    )
    assert response.status_code == 302
    assert response.headers.get("Set-Cookie")
    with client.session_transaction() as session:
        return dict(session)


def revoked_at(db, credentials):
    row = db.execute(
        "SELECT user_id, revoked_at FROM user_sessions WHERE session_id = ?",
        (credentials["session_id"],),
    ).fetchone()
    assert row["user_id"] == credentials["user_id"]
    return row["revoked_at"]


def assert_revoked_request(app, credentials, method, path, data=None):
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(credentials)
    response = client.open(path, method=method, data=data)
    assert response.status_code == 302
    assert response.location == "/auth/login"


@pytest.mark.parametrize("username, area", [("alice", "candidate"), ("acme", "employer")])
def test_logout_revokes_authorization_for_reads_and_writes(app, db, ids, username, area):
    client = app.test_client()
    credentials = sign_in(client, username)
    dashboard = f"/{area}/"
    assert client.get(dashboard).status_code == 200
    assert revoked_at(db, credentials) is None
    token = credentials["_csrf_token"]
    assert client.post("/auth/logout", data={"csrf_token": token}).status_code == 302
    assert revoked_at(db, credentials) is not None

    if area == "candidate":
        reads = [dashboard, "/candidate/profile", f"/candidate/resume/{ids[username]}"]
        write = "/candidate/profile"
        data = {"display_name": "Changed", "skills": "Python"}
    else:
        reads = [dashboard]
        write = "/employer/company"
        data = {"company_name": "Changed", "description": "Changed"}

    snapshot = list(db.iterdump())
    for path in reads:
        assert_revoked_request(app, credentials, "GET", path)
        assert list(db.iterdump()) == snapshot
    assert_revoked_request(app, credentials, "POST", write, {**data, "csrf_token": token})
    assert list(db.iterdump()) == snapshot


def test_relogin_rotates_only_the_current_client_session(app, db):
    client = app.test_client()
    independent_client = app.test_client()
    first = sign_in(client, "alice")
    independent = sign_in(independent_client, "alice")
    replacement = sign_in(client, "alice", first["_csrf_token"])
    assert len({first["session_id"], independent["session_id"], replacement["session_id"]}) == 3
    assert revoked_at(db, first) is not None
    assert revoked_at(db, replacement) is None
    assert_revoked_request(app, first, "GET", "/candidate/")

    assert client.post(
        "/auth/logout", data={"csrf_token": replacement["_csrf_token"]}
    ).status_code == 302
    assert revoked_at(db, replacement) is not None
    assert revoked_at(db, independent) is None
    assert independent_client.get("/candidate/").status_code == 200
