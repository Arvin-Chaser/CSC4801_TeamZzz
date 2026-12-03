import pytest


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("ws0", "        "),
        ("ws7", "abcdefg"),
        ("ws1", "a       "),
        ("ws1t", "\t\t\t\t\t\t\tx"),
        ("ws7s", "abcdefg "),
        ("ws_nb", "a\u00a0\u00a0\u00a0\u00a0\u00a0\u00a0\u00a0"),
    ],
)
def test_issue29_registration_rejects_fewer_than_8_non_whitespace_chars(client, db, username, password):
    response = client.post(
        "/auth/register",
        data={"username": username, "password": password, "role": "Candidate"},
    )
    assert response.status_code == 200
    assert b"Password must be at least 8 non-whitespace characters." in response.data
    row = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    assert row is None


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("valid_plain", "abcdefgh"),
        ("valid_phrase", "abcd efgh"),
    ],
)
def test_issue29_registration_accepts_8_or_more_non_whitespace_chars(client, db, username, password):
    response = client.post(
        "/auth/register",
        data={"username": username, "password": password, "role": "Candidate"},
    )
    assert response.status_code == 302
    row = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    assert row is not None

    login_resp = client.post(
        "/auth/login",
        data={"username": username, "password": password},
    )
    assert login_resp.status_code == 302
    assert login_resp.headers["Location"].endswith("/candidate/")
