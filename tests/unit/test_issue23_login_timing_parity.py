from unittest.mock import Mock

import pytest

from recruiting import auth
from recruiting.seed import DEMO_PASSWORD


def test_dummy_hash_matches_registration_and_seed_parameters(client, db):
    response = client.post(
        "/auth/register",
        data={"username": "newcandidate", "password": DEMO_PASSWORD, "role": "Candidate"},
    )
    assert response.status_code == 302

    dummy_prefix = auth.DUMMY_PASSWORD_HASH.split("$", 1)[0]
    assert dummy_prefix.startswith("scrypt:")
    for username in ("newcandidate", "alice"):
        user = db.execute(
            "SELECT password_hash FROM users WHERE username = ?", (username,)
        ).fetchone()
        assert user["password_hash"].split("$", 1)[0] == dummy_prefix


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("alice", "wrong-password"),
        ("unknown-user", "wrong-password"),
        ("unknown-user", "dummy-timing-parity-sentinel-not-a-user-password"),
    ],
)
def test_failed_login_checks_password_once(client, db, login, monkeypatch, username, password):
    user = db.execute(
        "SELECT password_hash FROM users WHERE username = ?", (username,)
    ).fetchone()
    expected_hash = user["password_hash"] if user is not None else auth.DUMMY_PASSWORD_HASH
    check_password = Mock(wraps=auth.check_password_hash)
    monkeypatch.setattr(auth, "check_password_hash", check_password)

    response = login(username, password)

    check_password.assert_called_once_with(expected_hash, password)
    assert response.status_code == 200
    assert b">Invalid username or password.<" in response.data
    with client.session_transaction() as session:
        assert "user_id" not in session


def test_valid_login_authenticates(client, login, ids):
    response = login("alice")

    assert response.status_code == 302
    assert response.headers["Location"] == "/candidate/"
    with client.session_transaction() as session:
        assert session["user_id"] == ids["alice"]
    assert client.get("/candidate/").status_code == 200
