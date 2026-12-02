import re
from datetime import datetime, timedelta, timezone

import pytest

from recruiting import candidate, employer
from recruiting.services import iso_utc


NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


def _insert_slot(db, ids, start_at):
    return db.execute(
        "INSERT INTO interview_slots(job_id, employer_id, start_at, end_at) VALUES (?, ?, ?, ?)",
        (ids["backend"], ids["acme"], iso_utc(start_at), iso_utc(start_at + timedelta(minutes=30))),
    ).lastrowid


def _slot_state(page, slot_id):
    action = f'action="/employer/slots/{slot_id}/delete"'
    row, = (row for row in re.findall(r"<tr\b[^>]*>.*?</tr>", page, re.DOTALL) if action in row)
    state, = re.findall(r'<span class="pill[^"]*"[^>]*>([^<]+)</span>', row)
    return state


@pytest.mark.parametrize("minutes_from_now", [-1, 0])
def test_started_unbooked_slot_is_expired_and_hidden_from_candidate(
    client, login, db, ids, monkeypatch, minutes_from_now
):
    monkeypatch.setattr(employer, "utc_now", lambda: NOW)
    monkeypatch.setattr(candidate, "utc_now", lambda: NOW)
    expired = _insert_slot(db, ids, NOW + timedelta(minutes=minutes_from_now))
    future = _insert_slot(db, ids, NOW + timedelta(hours=1))

    assert login("acme").status_code == 302
    dashboard = client.get("/employer/")
    assert dashboard.status_code == 200
    page = dashboard.get_data(as_text=True)
    assert _slot_state(page, expired) == "Expired"
    assert _slot_state(page, future) == "Available"

    assert login("bob").status_code == 302
    application_url = f"/candidate/applications/{ids['bob_backend']}"
    detail = client.get(application_url)
    assert detail.status_code == 200
    page = detail.get_data(as_text=True)
    assert f'action="{application_url}/book/{expired}"' not in page
    assert f'action="{application_url}/book/{future}"' in page


def test_started_booked_slot_stays_booked_and_only_unbooked_slot_can_be_deleted(
    client, login, db, ids, monkeypatch
):
    monkeypatch.setattr(employer, "utc_now", lambda: NOW)
    booked = db.execute("SELECT slot_id FROM bookings").fetchone()["slot_id"]
    past = NOW - timedelta(hours=1)
    db.execute(
        "UPDATE interview_slots SET start_at = ?, end_at = ? WHERE id = ?",
        (iso_utc(past), iso_utc(past + timedelta(minutes=30)), booked),
    )
    expired = _insert_slot(db, ids, past)

    assert login("acme").status_code == 302
    dashboard = client.get("/employer/")
    assert dashboard.status_code == 200
    assert _slot_state(dashboard.get_data(as_text=True), booked) == "Booked"

    assert client.post(f"/employer/slots/{expired}/delete").status_code == 302
    assert client.post(f"/employer/slots/{booked}/delete").status_code == 409
    assert db.execute("SELECT id FROM interview_slots WHERE id = ?", (expired,)).fetchone() is None
    assert db.execute("SELECT slot_id FROM bookings WHERE slot_id = ?", (booked,)).fetchone()


@pytest.mark.parametrize("start_at", ["2026-11-30T20:00:00+08:00", "invalid legacy timestamp"])
def test_unbooked_slot_with_offset_or_invalid_timestamp_is_unavailable(
    client, login, db, ids, monkeypatch, start_at
):
    monkeypatch.setattr(employer, "utc_now", lambda: NOW)
    slot = _insert_slot(db, ids, NOW)
    db.execute("UPDATE interview_slots SET start_at = ? WHERE id = ?", (start_at, slot))
    assert login("acme").status_code == 302
    dashboard = client.get("/employer/")
    assert dashboard.status_code == 200
    assert _slot_state(dashboard.get_data(as_text=True), slot) == "Expired"
