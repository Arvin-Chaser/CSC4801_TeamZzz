import pytest


@pytest.mark.parametrize(
    ("char", "count"),
    [
        ("a", 49999),
        ("_", 25000),
        ("%", 25000),
        ("\\", 25000),
        ("é", 25000),
    ],
    ids=["ascii_49999", "underscores_25000", "percent_25000", "backslash_25000", "multibyte_25000"],
)
def test_issue30_long_search_queries_return_200_instead_of_sqlite_500(client, login, char, count):
    login("alice")
    response = client.get("/candidate/search", query_string={"q": char * count})
    assert response.status_code == 200
    assert b"Search jobs" in response.data
    assert b"500 Internal Server Error" not in response.data


def test_issue30_normal_and_literal_wildcard_search_still_work(client, login, db):
    login("alice")
    normal = client.get("/candidate/search", query_string={"q": "Backend"})
    assert normal.status_code == 200
    assert b"Backend Engineer" in normal.data

    # Underscore must still match literally rather than acting as a single-char wildcard.
    underscores = client.get("/candidate/search", query_string={"q": "___"})
    assert underscores.status_code == 200
    assert b"Backend Engineer" not in underscores.data

    # Long fallback path should still return an actual matching job if present.
    employer_id = db.execute("SELECT id FROM users WHERE username = 'acme'").fetchone()["id"]
    long_token = "_" * 25000
    db.execute(
        "INSERT INTO jobs(employer_id, title, description, required_skills_json, created_at) VALUES (?, ?, ?, '[]', '2026-12-03T00:00:00+00:00')",
        (employer_id, "Long Underscore Role", f"prefix-{long_token}-suffix"),
    )
    db.commit()

    found = client.get("/candidate/search", query_string={"q": long_token})
    assert found.status_code == 200
    assert b"Long Underscore Role" in found.data
