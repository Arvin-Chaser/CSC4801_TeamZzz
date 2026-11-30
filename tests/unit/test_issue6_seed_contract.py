import json

from recruiting.matching import rank_jobs
from recruiting.services import book_slot


def test_fp_doc_3_reset_seed_contract(app, db, ids):
    runner = app.test_cli_runner()

    def reset_snapshot():
        result = runner.invoke(args=["reset-seed"])
        assert result.exit_code == 0, result.output

        # Password hashes use random salts. Compare the deterministic seed fields.
        queries = {
            "users": "SELECT id, username, role, created_at FROM users ORDER BY id",
            "candidates": "SELECT * FROM candidate_profiles ORDER BY user_id",
            "employers": "SELECT * FROM company_profiles ORDER BY user_id",
            "jobs": "SELECT * FROM jobs ORDER BY id",
            "applications": "SELECT * FROM applications ORDER BY id",
            "slots": "SELECT * FROM interview_slots ORDER BY id",
            "bookings": "SELECT * FROM bookings ORDER BY id",
        }
        return {name: list(map(dict, db.execute(query))) for name, query in queries.items()}

    first = reset_snapshot()
    assert len(first["candidates"]) >= 2
    assert len(first["employers"]) >= 2

    jobs = {
        job["id"]: (job["employer_id"], job["title"], json.loads(job["required_skills_json"]))
        for job in first["jobs"]
    }
    assert jobs[1] == (ids["acme"], "Backend Engineer", ["Python", "SQL"])
    assert jobs[2] == (ids["beta"], "Open Skills Role", [])
    assert jobs[3][2]
    assert {application["status"] for application in first["applications"]} == {
        "Pending", "Interviewing", "Rejected", "Accepted",
    }

    for username, job_id, expected in (
        ("alice", 1, 100),
        ("bob", 1, 50),
        ("carol", 1, 0),
        ("carol", 2, 100),
    ):
        scores = {job["id"]: job["match_score"] for job in rank_jobs(db, ids[username])}
        assert scores[job_id] == expected

    race_slot = next(
        slot["id"] for slot in first["slots"]
        if slot["job_id"] == 1 and slot["start_at"] == "2099-01-01T10:00:00+00:00"
    )
    # Each candidate must be able to book the same slot from a fresh seed.
    for username in ("bob", "dave"):
        assert reset_snapshot() == first
        application_id = ids[f"{username}_backend"]
        booking_id = book_slot(db, ids[username], application_id, race_slot)
        booking = db.execute("SELECT application_id, slot_id FROM bookings WHERE id = ?", (booking_id,))
        assert tuple(booking.fetchone()) == (application_id, race_slot)
