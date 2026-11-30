from datetime import datetime, timedelta, timezone

import pytest

from recruiting.services import (
    NotFoundError,
    apply_to_job,
    book_slot,
    create_slot,
    delete_job,
    delete_slot,
    update_application_status,
)


INT64_MAX = (1 << 63) - 1
TOO_LARGE = 1 << 63
ROUTES = [
    ("bob", "GET", "/candidate/jobs/{id}", 404),
    ("bob", "POST", "/candidate/jobs/{id}/apply", 404),
    ("bob", "POST", "/candidate/jobs/{id}/ai-insight", 404),
    ("bob", "GET", "/candidate/applications/{id}", 404),
    ("bob", "POST", "/candidate/applications/{id}/book/1", 404),
    ("bob", "POST", "/candidate/applications/{bob_backend}/book/{id}", 404),
    ("bob", "GET", "/candidate/resume/{id}", 403),
    ("bob", "POST", "/candidate/resume/{id}", 403),
    ("acme", "GET", "/employer/jobs/{id}/applicants", 404),
    ("acme", "GET", "/employer/jobs/{id}/edit", 404),
    ("acme", "POST", "/employer/jobs/{id}/edit", 404),
    ("acme", "POST", "/employer/jobs/{id}/delete", 404),
    ("acme", "POST", "/employer/applications/{id}/status", 404),
    ("acme", "POST", "/employer/applications/{id}/ai-insight", 404),
    ("acme", "POST", "/employer/slots/{id}/delete", 404),
]
SLOT_FORM_CASES = [
    (INT64_MAX, 404), (TOO_LARGE, 404), (10**30, 404), (-TOO_LARGE - 1, 404),
    (-1, 404), (0, 404), ("abc", 400), ("", 400),
]


@pytest.mark.parametrize("value", [INT64_MAX, TOO_LARGE, 10**30])
@pytest.mark.parametrize("username,method,route,expected", ROUTES)
def test_url_id_bounds(client, login, ids, username, method, route, expected, value):
    assert login(username).status_code == 302
    url = route.format(id=value, **ids)
    assert client.open(url, method=method).status_code == expected


@pytest.mark.parametrize("value,expected", SLOT_FORM_CASES)
def test_slot_create_job_id_bounds(client, login, value, expected):
    assert login("acme").status_code == 302
    assert client.post("/employer/slots", data={"job_id": value}).status_code == expected


@pytest.mark.parametrize("username,method,route,_expected", ROUTES)
def test_auth_and_role_precede_url_id_validation(client, login, ids, username, method, route, _expected):
    url = route.format(id=TOO_LARGE, **ids)
    response = client.open(url, method=method)
    assert response.status_code == 302
    assert response.headers["Location"] == "/auth/login"
    wrong_role = "acme" if username == "bob" else "bob"
    assert login(wrong_role).status_code == 302
    assert client.open(url, method=method).status_code == 403


def test_auth_and_role_precede_form_id_validation(client, login):
    data = {"job_id": TOO_LARGE}
    response = client.post("/employer/slots", data=data)
    assert response.status_code == 302
    assert response.headers["Location"] == "/auth/login"
    assert login("bob").status_code == 302
    assert client.post("/employer/slots", data=data).status_code == 403


def test_booking_ownership_precedes_slot_id_validation(client, login, ids):
    assert login("alice").status_code == 302
    assert client.post(f"/candidate/applications/{ids['bob_backend']}/book/{TOO_LARGE}").status_code == 403


START = datetime(2099, 6, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "service,args,message",
    [
        (apply_to_job, ("bob", TOO_LARGE), "Job not found"),
        (apply_to_job, (TOO_LARGE, "backend"), "Candidate not found"),
        (create_slot, ("acme", TOO_LARGE, START, START + timedelta(minutes=30)), "Job not found"),
        (delete_job, ("acme", TOO_LARGE), "Job not found"),
        (update_application_status, ("acme", TOO_LARGE, "Interviewing"), "Application not found"),
        (delete_slot, ("acme", TOO_LARGE), "Interview slot not found"),
        (book_slot, ("bob", TOO_LARGE, 1), "Application not found"),
        (book_slot, ("bob", "bob_backend", TOO_LARGE), "Interview slot not found"),
    ],
)
def test_service_id_bounds(db, ids, service, args, message):
    resolved_args = [ids[arg] if isinstance(arg, str) and arg in ids else arg for arg in args]
    with pytest.raises(NotFoundError, match=f"^{message}$") as error:
        service(db, *resolved_args)
    assert error.value.status_code == 404
    assert not db.in_transaction


def test_invalid_session_id_is_cleared(client):
    with client.session_transaction() as session:
        session["user_id"] = TOO_LARGE
    response = client.get("/candidate/")
    assert response.status_code == 302
    assert response.headers["Location"] == "/auth/login"
    with client.session_transaction() as session:
        assert "user_id" not in session
