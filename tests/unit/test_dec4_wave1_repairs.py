from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from recruiting.db import get_db
from recruiting.matching import normalize_skills, rank_applicants, skill_match_score
from recruiting.seed import DEMO_PASSWORD


def _register_and_login(client, username: str, password: str = "StrongPass123!", role: str = "Candidate"):
    reg = client.post(
        "/auth/register",
        data={"username": username, "password": password, "role": role},
        follow_redirects=False,
    )
    assert reg.status_code == 302
    client.post("/auth/logout", follow_redirects=False)
    res = client.post(
        "/auth/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert res.status_code == 302
    return res


def test_issue33_requirements_includes_tzdata():
    root = Path(__file__).resolve().parents[2]
    req_text = (root / "requirements.txt").read_text(encoding="utf-8")
    lock_text = (root / "requirements.lock").read_text(encoding="utf-8")
    combined = f"{req_text}\n{lock_text}"
    assert any(line.strip().lower().startswith("tzdata") for line in combined.splitlines())
    tz = ZoneInfo("Asia/Shanghai")
    assert tz.key == "Asia/Shanghai"


def test_issue34_register_username_allows_80_unicode_code_points_without_utf16_maxlength(client):
    page = client.get("/auth/register")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'name="username" maxlength="80"' not in html

    # 2 astral emoji (4 UTF-16 code units) + 78 ASCII chars = 80 Unicode code points, 82 UTF-16 units.
    username_80 = "\U0001f600\U0001f600" + ("a" * 78)
    assert len(username_80) == 80
    reg = client.post(
        "/auth/register",
        data={"username": username_80, "password": "StrongPass123!", "role": "Candidate"},
        follow_redirects=False,
    )
    assert reg.status_code == 302

    client.post("/auth/logout", follow_redirects=False)
    login_resp = client.post(
        "/auth/login",
        data={"username": username_80, "password": "StrongPass123!"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 302

    username_81 = "\U0001f600\U0001f600" + ("b" * 79)
    assert len(username_81) == 81
    client.post("/auth/logout", follow_redirects=False)
    too_long = client.post(
        "/auth/register",
        data={"username": username_81, "password": "StrongPass123!", "role": "Candidate"},
        follow_redirects=False,
    )
    assert too_long.status_code == 200
    assert "Username is too long." in too_long.get_data(as_text=True)


def test_issue40_single_line_fields_reject_embedded_newlines(client, login, db, ids):
    login("acme")
    for bad_title in ("Senior Engineer\nPython Platform", "Senior Engineer\rPython Platform"):
        resp = client.post(
            "/employer/jobs/new",
            data={
                "title": bad_title,
                "description": "Valid description",
                "required_skills": "Python",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400

    for bad_title in ("Edited\nTitle", "Edited\rTitle"):
        resp = client.post(
            f"/employer/jobs/{ids['backend']}/edit",
            data={
                "title": bad_title,
                "description": "Valid description",
                "required_skills": "Python",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400

    for bad_company in ("Acme\nLabs", "Acme\rLabs"):
        resp = client.post(
            "/employer/company",
            data={"company_name": bad_company, "description": "Valid description"},
            follow_redirects=False,
        )
        assert resp.status_code == 400

    client.post("/auth/logout", follow_redirects=False)
    login("bob")
    for bad_name in ("Bob\nSmith", "Bob\rSmith"):
        resp = client.post(
            "/candidate/profile",
            data={"display_name": bad_name, "skills": "Python"},
            follow_redirects=False,
        )
        assert resp.status_code == 400

    row = db.execute(
        "SELECT display_name FROM candidate_profiles WHERE user_id = ?",
        (ids["bob"],),
    ).fetchone()
    assert "\n" not in row["display_name"]
    assert "\r" not in row["display_name"]


def test_issue44_cr_separated_skills_split_consistently(client, login, db):
    assert normalize_skills("Python\rSQL") == ["Python", "SQL"]
    assert normalize_skills("Python\r\nSQL\rDocker") == ["Python", "SQL", "Docker"]

    login("acme")
    create_resp = client.post(
        "/employer/jobs/new",
        data={
            "title": "CR Skills Role",
            "description": "Checks standalone CR splitting.",
            "required_skills": "Python\rSQL",
        },
        follow_redirects=False,
    )
    assert create_resp.status_code == 302
    job = db.execute(
        "SELECT id, required_skills_json FROM jobs WHERE title = ?",
        ("CR Skills Role",),
    ).fetchone()
    assert job["required_skills_json"] == '["Python","SQL"]'

    client.post("/auth/logout", follow_redirects=False)
    login("alice")
    detail = client.get(f"/candidate/jobs/{job['id']}")
    assert detail.status_code == 200
    assert "100%" in detail.get_data(as_text=True)


def test_issue55_employer_slot_table_shows_booker_username(client, login, db, ids):
    # Give bob the exact same display name as alice, then have both book slots.
    db.execute(
        "UPDATE candidate_profiles SET display_name = 'Alice Chen' WHERE user_id IN (?, ?)",
        (ids["alice"], ids["bob"]),
    )
    db.execute(
        "UPDATE applications SET status = 'Interviewing' WHERE id IN (?, ?)",
        (ids["alice_backend"], ids["bob_backend"]),
    )
    now = datetime.now(timezone.utc) + timedelta(days=3)
    s1_start = now.replace(minute=0, second=0, microsecond=0)
    s1_end = s1_start + timedelta(minutes=30)
    s2_start = s1_end + timedelta(minutes=30)
    s2_end = s2_start + timedelta(minutes=30)
    db.execute("DELETE FROM bookings")
    cur1 = db.execute(
        "INSERT INTO interview_slots(job_id, employer_id, start_at, end_at) VALUES (?, ?, ?, ?)",
        (ids["backend"], ids["acme"], s1_start.isoformat(), s1_end.isoformat()),
    )
    cur2 = db.execute(
        "INSERT INTO interview_slots(job_id, employer_id, start_at, end_at) VALUES (?, ?, ?, ?)",
        (ids["backend"], ids["acme"], s2_start.isoformat(), s2_end.isoformat()),
    )
    db.execute(
        "INSERT INTO bookings(application_id, slot_id, booked_at) VALUES (?, ?, ?)",
        (ids["alice_backend"], cur1.lastrowid, now.isoformat()),
    )
    db.execute(
        "INSERT INTO bookings(application_id, slot_id, booked_at) VALUES (?, ?, ?)",
        (ids["bob_backend"], cur2.lastrowid, now.isoformat()),
    )
    db.commit()

    login("acme")
    resp = client.get("/employer/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "(alice)" in html
    assert "(bob)" in html


def test_issue42_cross_employer_job_delete_returns_403_and_keeps_job(client, login, db):
    login("acme")
    created = client.post(
        "/employer/jobs/new",
        data={
            "title": "Acme Protected Delete Target",
            "description": "Owned by Acme.",
            "required_skills": "Python",
        },
        follow_redirects=False,
    )
    assert created.status_code == 302
    job_id = db.execute(
        "SELECT id FROM jobs WHERE title = ?",
        ("Acme Protected Delete Target",),
    ).fetchone()["id"]

    client.post("/auth/logout", follow_redirects=False)
    login("beta")
    resp = client.post(f"/employer/jobs/{job_id}/delete", follow_redirects=False)
    assert resp.status_code == 403
    still_there = db.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert still_there is not None


def test_issue43_applicant_tie_break_uses_candidate_id_not_application_id(client, login, db):
    login("acme")
    created = client.post(
        "/employer/jobs/new",
        data={
            "title": "Tie Break Ordering Job",
            "description": "Tests candidate_id tie-break.",
            "required_skills": "Python, SQL",
        },
        follow_redirects=False,
    )
    assert created.status_code == 302
    job_id = db.execute(
        "SELECT id FROM jobs WHERE title = ?",
        ("Tie Break Ordering Job",),
    ).fetchone()["id"]
    client.post("/auth/logout", follow_redirects=False)

    # Register cand_low first (smaller user_id) and cand_high second (larger user_id).
    _register_and_login(client, "cand_low_tie")
    client.post("/candidate/profile", data={"display_name": "Identical Name", "skills": "Python, SQL"})
    client.post("/auth/logout", follow_redirects=False)

    _register_and_login(client, "cand_high_tie")
    client.post("/candidate/profile", data={"display_name": "Identical Name", "skills": "Python, SQL"})
    # cand_high applies FIRST -> gets smaller application_id.
    app_high = client.post(f"/candidate/jobs/{job_id}/apply", follow_redirects=False)
    assert app_high.status_code == 302
    client.post("/auth/logout", follow_redirects=False)

    # cand_low applies SECOND -> gets larger application_id, but smaller candidate_id.
    client.post("/auth/login", data={"username": "cand_low_tie", "password": "StrongPass123!"})
    app_low = client.post(f"/candidate/jobs/{job_id}/apply", follow_redirects=False)
    assert app_low.status_code == 302

    ranked = rank_applicants(db, job_id)
    assert len(ranked) == 2
    assert ranked[0]["username"] == "cand_low_tie"
    assert ranked[1]["username"] == "cand_high_tie"
    assert ranked[0]["candidate_id"] < ranked[1]["candidate_id"]
    assert ranked[0]["application_id"] > ranked[1]["application_id"]

    client.post("/auth/logout", follow_redirects=False)
    login("acme")
    page = client.get(f"/employer/jobs/{job_id}/applicants")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert html.index("cand_low_tie") < html.index("cand_high_tie")


def test_issue45_candidate_applications_page_isolates_owner(client, login, ids):
    login("carol")
    resp = client.get("/candidate/applications")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    # Carol applied to Backend Engineer, NOT Open Skills Role (which Alice applied to).
    assert "Backend Engineer" in html
    assert f"/candidate/applications/{ids['carol_backend']}" in html
    assert "Open Skills Role" not in html
    assert f"/candidate/applications/{ids['alice_backend']}" not in html
    assert f"/candidate/applications/{ids['alice_open']}" not in html


def test_issue50_employer_dashboard_isolates_slots_per_employer(client, login, db, ids):
    # Create a distinct future slot owned by beta.
    beta_job = db.execute("SELECT id FROM jobs WHERE employer_id = ?", (ids["beta"],)).fetchone()
    if beta_job is None:
        cur = db.execute(
            "INSERT INTO jobs(employer_id, title, description, required_skills_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (ids["beta"], "Beta Exclusive Role", "Beta desc", '["Go"]', datetime.now(timezone.utc).isoformat()),
        )
        beta_job_id = cur.lastrowid
    else:
        beta_job_id = beta_job["id"]

    cur = db.execute(
        "INSERT INTO interview_slots(job_id, employer_id, start_at, end_at) VALUES (?, ?, ?, ?)",
        (beta_job_id, ids["beta"], "2031-08-19T02:00:00+00:00", "2031-08-19T02:30:00+00:00"),
    )
    beta_slot_id = cur.lastrowid
    db.commit()

    login("acme")
    resp = client.get("/employer/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert f"/employer/slots/{beta_slot_id}/delete" not in html
    assert "2031-08-19" not in html
    assert "Beta Exclusive Role" not in html


def test_issue51_match_percentage_uses_floor_not_round(client, login, db):
    # 2/3 = 66.666...% -> floor is 66, round would be 67.
    assert skill_match_score(["Python", "SQL"], ["Python", "SQL", "Docker"]) == 66
    # 1/6 = 16.666...% -> floor is 16, round would be 17.
    assert skill_match_score(["Python"], ["Python", "SQL", "Docker", "Flask", "Redis", "Go"]) == 16

    login("acme")
    client.post(
        "/employer/jobs/new",
        data={
            "title": "Floor Arithmetic Job",
            "description": "Needs 3 skills.",
            "required_skills": "Python, SQL, Rust",
        },
        follow_redirects=False,
    )
    job_id = db.execute(
        "SELECT id FROM jobs WHERE title = ?",
        ("Floor Arithmetic Job",),
    ).fetchone()["id"]
    client.post("/auth/logout", follow_redirects=False)

    login("alice")
    # Alice has Python, SQL, Flask -> matches 2/3 -> 66% (not 67%).
    detail = client.get(f"/candidate/jobs/{job_id}")
    assert detail.status_code == 200
    html = detail.get_data(as_text=True)
    assert "66%" in html
    assert "67%" not in html


def test_issue52_job_creation_rejects_blank_title(client, login, db):
    login("acme")
    before_count = db.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]

    for blank_title in ("", "   ", "\t  "):
        resp = client.post(
            "/employer/jobs/new",
            data={
                "title": blank_title,
                "description": "Valid description for blank title test.",
                "required_skills": "Python",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400

    after_count = db.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"]
    assert after_count == before_count
