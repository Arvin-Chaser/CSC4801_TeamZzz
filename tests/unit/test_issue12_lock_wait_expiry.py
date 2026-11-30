from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event

import pytest

from recruiting import services
from recruiting.db import get_db, transaction


START = datetime(2030, 1, 1, 10, tzinfo=timezone.utc)
BEFORE_START = START - timedelta(seconds=1)


@pytest.fixture
def empty_schedule(db):
    db.execute("DELETE FROM bookings")
    db.execute("DELETE FROM interview_slots")
    return db


@pytest.fixture
def run_across_slot_start(app, db, monkeypatch):
    def run(operation):
        starting_transaction = Event()
        current_time = BEFORE_START
        monkeypatch.setattr(services, "utc_now", lambda: current_time)

        def trace(sql):
            if sql == "BEGIN IMMEDIATE":
                starting_transaction.set()

        def attempt():
            with app.app_context():
                connection = get_db()
                connection.set_trace_callback(trace)
                return operation(connection)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction(db, immediate=True):
                future = pool.submit(attempt)
                assert starting_transaction.wait(timeout=4), "Worker never attempted BEGIN IMMEDIATE"
                current_time = START + timedelta(seconds=1)
            return future.result(timeout=5)

    return run


def test_booking_expires_while_waiting_for_write_lock(empty_schedule, ids, run_across_slot_start):
    slot = services.create_slot(
        empty_schedule, ids["acme"], ids["backend"], START,
        START + timedelta(minutes=30), now=BEFORE_START,
    )

    with pytest.raises(services.DomainError) as error:
        run_across_slot_start(
            lambda conn: services.book_slot(conn, ids["bob"], ids["bob_backend"], slot)
        )

    assert (error.value.status_code, error.value.message) == (
        409, "Interview slot is no longer in the future",
    )
    assert empty_schedule.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0


def test_slot_creation_expires_while_waiting_for_write_lock(empty_schedule, ids, run_across_slot_start):
    with pytest.raises(services.DomainError) as error:
        run_across_slot_start(
            lambda conn: services.create_slot(
                conn, ids["acme"], ids["backend"], START, START + timedelta(minutes=30),
            )
        )

    assert (error.value.status_code, error.value.message) == (
        400, "Interview slots must be in the future",
    )
    assert empty_schedule.execute("SELECT COUNT(*) FROM interview_slots").fetchone()[0] == 0


def test_concurrent_booking_preserves_slot_already_booked(app, empty_schedule, ids):
    slot = services.create_slot(
        empty_schedule, ids["acme"], ids["backend"], START,
        START + timedelta(minutes=30), now=BEFORE_START,
    )
    ready = Barrier(2)

    def attempt(candidate):
        with app.app_context():
            connection = get_db()
            ready.wait(timeout=5)
            try:
                booking_id = services.book_slot(
                    connection, ids[candidate], ids[f"{candidate}_backend"], slot,
                    now=BEFORE_START,
                )
            except services.DomainError as error:
                return error.status_code, error.message
            return booking_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt, candidate) for candidate in ("bob", "dave")]
        outcomes = [future.result(timeout=10) for future in futures]

    bookings = empty_schedule.execute("SELECT id, slot_id FROM bookings").fetchall()
    assert len(bookings) == 1
    assert bookings[0]["slot_id"] == slot
    assert (409, "Slot already booked") in outcomes
    assert bookings[0]["id"] in outcomes
