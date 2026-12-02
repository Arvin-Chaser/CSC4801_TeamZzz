import re
import sqlite3
from contextlib import closing
from html import unescape
from urllib.parse import urlencode

import pytest

from recruiting import create_app
from recruiting.db import transaction


def post_slot(client, job_id, start="2099-08-01T23:45:05", end="2099-08-02T00:15:05"):
    return client.post("/employer/slots", data={"job_id": job_id, "start_at": start, "end_at": end})


def test_job_edit_checks_ownership_after_acquiring_write_lock(app, client, login, db, ids):
    login("acme")
    job_id = db.execute(
        "INSERT INTO jobs(employer_id, title, description, created_at) VALUES (?, 'Original', 'Role', '')",
        (ids["acme"],),
    ).lastrowid
    deleted = []
    with closing(sqlite3.connect(app.config["DATABASE"], isolation_level=None)) as writer:
        def delete_before_lock(sql):
            if sql.startswith("BEGIN") and not deleted:
                deleted.append(writer.execute("DELETE FROM jobs WHERE id = ?", (job_id,)).rowcount)

        db.set_trace_callback(delete_before_lock)
        try:
            response = client.post(
                f"/employer/jobs/{job_id}/edit", data={"title": "Edited", "description": "Valid"},
            )
        finally:
            db.set_trace_callback(None)

    assert deleted == [1]
    assert response.status_code == 404
    assert b"Job not found" in response.data
    assert not db.in_transaction
    assert b"Job updated" not in client.get("/employer/").data


def test_job_edit_zero_updated_rows_is_not_success(client, login, db, ids):
    login("acme")
    db.execute("CREATE TEMP TRIGGER ignore_job_update BEFORE UPDATE ON jobs BEGIN SELECT RAISE(IGNORE); END")
    response = client.post(
        f"/employer/jobs/{ids['backend']}/edit", data={"title": "Edited", "description": "Valid"},
    )
    assert response.status_code == 404
    assert not db.in_transaction


@pytest.mark.parametrize(
    "username,path,query,update,id_key,old_text,new_text",
    [
        (
            "acme", "/employer/", "FROM interview_slots s\n",
            "UPDATE jobs SET title = 'Concurrent title' WHERE id = ?", "backend",
            "Backend Engineer", "Concurrent title",
        ),
        (
            "acme", "/employer/jobs/{backend}/applicants", "SELECT id, required_skills_json",
            """UPDATE jobs SET required_skills_json = '["Zircon"]' WHERE id = ?""", "backend",
            'class="pill matched">Python', "Missing: Zircon",
        ),
        (
            "bob", "/candidate/", "SELECT j.id, j.title",
            """UPDATE candidate_profiles SET skills_json = '["Zircon"]' WHERE user_id = ?""", "bob",
            "Matched: Python", ">Zircon</strong>",
        ),
    ],
)
def test_page_reads_use_one_snapshot(
    app, client, login, db, ids, username, path, query, update, id_key, old_text, new_text,
):
    login(username)
    path = path.format(**ids)
    changes = []
    with closing(sqlite3.connect(app.config["DATABASE"], isolation_level=None)) as writer:
        def commit_between_reads(sql):
            if query in sql and not changes:
                changes.append(writer.execute(update, (ids[id_key],)).rowcount)

        db.set_trace_callback(commit_between_reads)
        try:
            response = client.get(path)
        finally:
            db.set_trace_callback(None)

    assert changes == [1]
    assert response.status_code == 200
    assert old_text in response.text
    assert new_text not in response.text
    assert not db.in_transaction
    assert new_text in client.get(path).text


def test_write_lock_timeout_serves_retryable_error(app, client, login, db, ids):
    login("acme")
    before = db.execute("SELECT COUNT(*) FROM interview_slots").fetchone()[0]
    db.execute("PRAGMA busy_timeout = 10")
    with closing(sqlite3.connect(app.config["DATABASE"], isolation_level=None)) as writer:
        with transaction(writer, immediate=True):
            response = post_slot(client, ids["backend"])
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert "Service Unavailable" in response.text
    assert "database is locked" not in response.text
    assert db.execute("SELECT COUNT(*) FROM interview_slots").fetchone()[0] == before
    assert not db.in_transaction
    assert post_slot(client, ids["backend"]).status_code == 302


def test_overlap_is_employer_wide_and_allows_adjacent_slots(client, login, db, ids):
    login("acme")
    job_id = db.execute(
        "INSERT INTO jobs(employer_id, title, description, created_at) VALUES (?, 'Other', 'Role', '')",
        (ids["acme"],),
    ).lastrowid
    assert post_slot(client, ids["backend"]).status_code == 302
    assert post_slot(client, ids["backend"]).status_code == 409
    response = post_slot(client, job_id, "2099-08-02T00:15:04", "2099-08-02T00:45:04")
    assert response.status_code == 409
    assert "overlaps existing availability" in response.text
    assert post_slot(client, job_id, "2099-08-02T00:15:05", "2099-08-02T00:45:05").status_code == 302
    login("beta")
    assert post_slot(client, ids["open_role"]).status_code == 302


@pytest.mark.parametrize(
    "start,end,expected",
    [
        ("10:00:00", "10:30:00", "2099-08-01 18:00–18:30"),
        ("10:00:05", "10:30:00", "2099-08-01 18:00:05–18:30:00"),
        ("10:00:00", "10:30:05", "2099-08-01 18:00:00–18:30:05"),
        ("15:45:00", "16:15:00", "2099-08-01 23:45–2099-08-02 00:15"),
        ("15:45:05", "16:15:05", "2099-08-01 23:45:05–2099-08-02 00:15:05"),
    ],
)
def test_slot_range_format(app, start, end, expected):
    localrange = app.jinja_env.filters["localrange"]
    actual = localrange(f"2099-08-01T{start}+00:00", f"2099-08-01T{end}+00:00")
    assert actual == f"{expected} (Asia/Shanghai)"


@pytest.mark.parametrize("offset", ["+16:60", "-00:99", "+1660", "+08:00:00.5", "+08:00:60"])
def test_invalid_offset_returns_400(client, login, ids, offset):
    login("acme")
    response = post_slot(client, ids["backend"], f"2099-08-01T10:00{offset}", "2099-08-01T10:30")
    assert response.status_code == 400
    assert "Invalid date/time" in response.text


def test_browser_sized_resume_and_skill_resubmissions(client, login, db, ids):
    login("bob")
    resume_path = f"/candidate/resume/{ids['bob']}"
    lf = "\n" * 78000 + "x" * 78000
    crlf = lf.replace("\n", "\r\n")
    assert len(urlencode({"resume_text": lf})) < 500_000
    assert len(urlencode({"resume_text": crlf})) > 500_000
    assert client.post(resume_path, data={"resume_text": lf}).status_code == 302
    assert client.post(resume_path, data={"resume_text": crlf}).status_code == 302
    assert db.execute("SELECT resume_text FROM candidate_profiles WHERE user_id = ?", (ids["bob"],)).fetchone()[0] == crlf

    skills = [f"Skill{i:06d}" for i in range(34000)]
    compact, rendered = ";".join(skills), ", ".join(skills)
    assert len(urlencode({"skills": compact})) < 500_000
    assert len(urlencode({"skills": rendered})) > 500_000
    for value in (compact, rendered):
        response = client.post("/candidate/profile", data={"display_name": "Bob", "skills": value})
        assert response.status_code == 302
    login("acme")
    for value in (compact, rendered):
        response = client.post(
            f"/employer/jobs/{ids['backend']}/edit",
            data={"title": "Backend Engineer", "description": "Description", "required_skills": value},
        )
        assert response.status_code == 302


def test_form_memory_limit_tracks_content_length(tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_CONTENT_LENGTH", "256")
    config = {"DATABASE": str(tmp_path / "limits.sqlite3")}
    app = create_app(config)
    assert app.config["MAX_FORM_MEMORY_SIZE"] == 256
    assert app.test_client().post("/auth/register", data={"username": "x" * 256}).status_code == 413
    override = create_app({**config, "MAX_CONTENT_LENGTH": 1024})
    assert override.config["MAX_FORM_MEMORY_SIZE"] == 1024


@pytest.mark.parametrize(
    "username,path,field",
    [
        ("bob", "/candidate/resume/{bob}", "resume_text"),
        ("bob", "/candidate/profile", "display_name"),
        ("bob", "/candidate/profile", "skills"),
        ("acme", "/employer/jobs/new", "title"),
        ("acme", "/employer/jobs/{backend}/edit", "description"),
        ("acme", "/employer/jobs/{backend}/edit", "required_skills"),
        ("acme", "/employer/company", "company_name"),
        ("acme", "/employer/company", "description"),
    ],
)
def test_text_fields_reject_nul_and_encoded_surrogates(client, login, ids, username, path, field):
    login(username)
    fields = {"display_name": "Bob", "company_name": "Acme", "title": "Role", "description": "Description"}
    for invalid in ("%00", "%ED%A0%80", "%ed%bf%bf"):
        body = urlencode({**fields, field: "before" + invalid + "after"}).replace("%25", "%")
        response = client.post(
            path.format(**ids), data=body, content_type="application/x-www-form-urlencoded",
        )
        assert response.status_code == 400
        assert "valid Unicode and no NUL" in response.text


def test_multipart_resume_rejects_surrogate_but_allows_replacement_character(client, login, ids):
    login("bob")
    path = f"/candidate/resume/{ids['bob']}"
    body = b'--form\r\nContent-Disposition: form-data; name="resume_text"\r\n\r\n'
    with client.session_transaction() as session:
        headers = {"X-CSRF-Token": session["_csrf_token"]}
    for value, expected in [(b"\xed\xa0\x80", 400), ("\ufffd".encode(), 302)]:
        response = client.post(
            path, data=body + value + b"\r\n--form--\r\n",
            content_type="multipart/form-data; boundary=form", headers=headers,
        )
        assert response.status_code == expected


def test_resume_textarea_preserves_leading_lines_and_literal_percent_text(client, login, db, ids):
    login("bob")
    path = f"/candidate/resume/{ids['bob']}"
    resume = "\n\n<plain text> %ED%A0%80 \U0001f600\n"
    assert client.post(path, data={"resume_text": resume}).status_code == 302
    textarea = re.search(r'<textarea name="resume_text"[^>]*>(.*?)</textarea>', client.get(path).text, re.S)
    assert textarea is not None
    assert unescape(textarea[1]) == "\n" + resume
    assert db.execute("SELECT resume_text FROM candidate_profiles WHERE user_id = ?", (ids["bob"],)).fetchone()[0] == resume


def test_long_titles_and_skills_can_wrap(client):
    css = client.get("/static/style.css").text
    rule = re.search(r"([^{}]+)\{\s*overflow-wrap: anywhere;\s*word-break: break-word;\s*min-width: 0;", css)
    assert rule is not None
    assert {".job-title-row > *", ".job-card", ".job-body", ".pill-group", ".pill"} <= {
        selector.strip() for selector in rule[1].split(",")
    }
    assert re.search(r"\.pill\s*\{[^}]*white-space: normal;", css)


def test_bookable_slot_rows_supply_timestamp_and_expiry_controls(client, login, ids):
    login("bob")
    page = client.get(f"/candidate/applications/{ids['bob_backend']}").text
    assert 'data-slot-start="2099-01-01T10:00:00+00:00"' in page
    assert 'data-slot-status aria-live="polite"' in page
    assert 'type="submit">Book</button>' in page
    script = client.get("/static/app.js").text
    assert "Date.parse(slot.dataset.slotStart)" in script
    assert "Date.now()" in script
    assert "now >= slot.startMs" in script
    assert 'slot.status.textContent = "Expired"' in script
    assert "slot.button.disabled = true" in script
    assert "setTimeout(update," in script


@pytest.mark.parametrize("malformed", ["0_1", "１", "١", "+1", " 1"])
def test_slot_form_rejects_non_ascii_digit_ids(client, login, malformed):
    login("acme")
    response = post_slot(client, malformed)
    assert response.status_code == 400
    assert "Invalid job ID" in response.text


def test_foreign_job_and_resume_are_checked_before_text_or_date_validation(client, login, ids):
    login("beta")
    assert client.post(f"/employer/jobs/{ids['backend']}/edit", data={"title": "\x00"}).status_code == 403
    assert post_slot(client, ids["backend"], "invalid", "invalid").status_code == 403
    login("bob")
    assert client.post(f"/candidate/resume/{ids['alice']}", data={"resume_text": "\x00"}).status_code == 403
