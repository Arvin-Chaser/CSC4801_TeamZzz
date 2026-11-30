import pytest


@pytest.mark.parametrize(
    "start_at, end_at",
    [
        ("9999-12-31T23:00:00Z", "9999-12-31T23:30:00Z"),
        ("9999-12-31T15:30:00Z", "9999-12-31T16:00:00Z"),
        ("0001-01-01T00:00:00+08:00", "0001-01-01T00:30:00+08:00"),
    ],
)
def test_fp_sched_1_rejects_slot_timezone_overflow(client, login, db, ids, start_at, end_at):
    before = db.execute("SELECT COUNT(*) FROM interview_slots").fetchone()[0]
    login("acme")
    response = client.post(
        "/employer/slots",
        data={"job_id": ids["backend"], "start_at": start_at, "end_at": end_at},
    )
    assert response.status_code == 400
    assert b"Invalid date/time" in response.data
    assert db.execute("SELECT COUNT(*) FROM interview_slots").fetchone()[0] == before
    assert client.get("/employer/").status_code == 200

    login("bob")
    assert client.get(f"/candidate/applications/{ids['bob_backend']}").status_code == 200


def test_fp_sched_1_legacy_slot_timezone_overflow_renders(app, client, login, db, ids):
    start_at = "9999-12-31T23:00:00Z"
    end_at = "9999-12-31T23:30:00Z"
    db.execute(
        "INSERT INTO interview_slots(job_id, employer_id, start_at, end_at) VALUES (?, ?, ?, ?)",
        (ids["backend"], ids["acme"], start_at, end_at),
    )
    db.commit()

    filters = app.jinja_env.filters
    expected = f"{start_at}–{end_at}"
    assert filters["localtime"](start_at) == start_at
    assert filters["localrange"](start_at, end_at) == expected
    assert filters["localrange"](start_at) == start_at
    assert filters["localrange"]("9999-12-31T15:30:00Z", end_at) == f"9999-12-31T15:30:00Z–{end_at}"

    login("acme")
    employer_page = client.get("/employer/")
    assert employer_page.status_code == 200
    assert expected in employer_page.get_data(as_text=True)

    login("bob")
    candidate_page = client.get(f"/candidate/applications/{ids['bob_backend']}")
    assert candidate_page.status_code == 200
    assert expected in candidate_page.get_data(as_text=True)


@pytest.mark.parametrize(
    "start_at, end_at",
    [
        ("9999-12-31T15:00:00Z", "9999-12-31T15:30:00Z"),
        ("9999-12-31T23:00", "9999-12-31T23:30"),
    ],
)
def test_fp_sched_1_valid_slot_near_timezone_bound(client, login, db, ids, start_at, end_at):
    login("acme")
    response = client.post(
        "/employer/slots",
        data={"job_id": ids["backend"], "start_at": start_at, "end_at": end_at},
    )
    assert response.status_code == 302
    slot = db.execute("SELECT start_at, end_at FROM interview_slots ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(slot) == ("9999-12-31T15:00:00+00:00", "9999-12-31T15:30:00+00:00")

    expected = "9999-12-31 23:00–23:30 (Asia/Shanghai)"
    employer_page = client.get("/employer/")
    assert employer_page.status_code == 200
    assert expected in employer_page.get_data(as_text=True)

    login("bob")
    candidate_page = client.get(f"/candidate/applications/{ids['bob_backend']}")
    assert candidate_page.status_code == 200
    assert expected in candidate_page.get_data(as_text=True)
