from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import closing

import pytest
from werkzeug.test import EnvironBuilder, run_wsgi_app

from recruiting import auth, create_app
from recruiting.ai_advisor import (
    _contains_leak_or_injection_artifact,
    _validate_structured_output,
    generate_candidate_insight,
    generate_employer_insight,
)
from recruiting.db import get_db, reset_db, transaction
from recruiting.seed import DEMO_PASSWORD, seed_demo_data


def _make_seeded_app(tmp_path, name: str = "wave2.sqlite3", **overrides):
    config = {
        "TESTING": True,
        "DATABASE": str(tmp_path / name),
        "SECRET_KEY": "wave2-test-secret-key-value",
        "DEMO_MODE": False,
        "LOGIN_MAX_FAILURES_PER_USER": 5,
        "LOGIN_MAX_FAILURES_PER_IP": 50,
        "LOGIN_RATE_LIMIT_WINDOW_SECONDS": 300,
    }
    config.update(overrides)
    app = create_app(config)
    with app.app_context():
        reset_db()
        seed_demo_data(get_db())
    return app


def test_issue35_login_counter_keys_match_case_sensitive_usernames(tmp_path):
    # Scenario C: 5 failed logins on ALICE must not lock out distinct account alice.
    app_c = _make_seeded_app(tmp_path, "issue35_c.sqlite3")
    reg = app_c.test_client().post(
        "/auth/register",
        data={"username": "ALICE", "password": "UpperAlicePass1!", "role": "Candidate"},
    )
    assert reg.status_code == 302

    for _ in range(5):
        r = app_c.test_client().post(
            "/auth/login", data={"username": "ALICE", "password": "wrong-password"}
        )
        assert r.status_code == 200
    assert (
        app_c.test_client()
        .post("/auth/login", data={"username": "ALICE", "password": "UpperAlicePass1!"})
        .status_code
        == 429
    )
    assert (
        app_c.test_client()
        .post("/auth/login", data={"username": "alice", "password": DEMO_PASSWORD})
        .status_code
        == 302
    )

    # Scenario D: successful login as ALICE must not reset alice's failure counter.
    app_d = _make_seeded_app(tmp_path, "issue35_d.sqlite3")
    reg_d = app_d.test_client().post(
        "/auth/register",
        data={"username": "ALICE", "password": "UpperAlicePass1!", "role": "Candidate"},
    )
    assert reg_d.status_code == 302

    for _ in range(4):
        r = app_d.test_client().post(
            "/auth/login", data={"username": "alice", "password": "wrong-password"}
        )
        assert r.status_code == 200

    assert (
        app_d.test_client()
        .post("/auth/login", data={"username": "ALICE", "password": "UpperAlicePass1!"})
        .status_code
        == 302
    )

    # 5th failure on alice reaches the per-user cap (5), so the next attempt is rate-limited.
    fifth = app_d.test_client().post(
        "/auth/login", data={"username": "alice", "password": "wrong-password"}
    )
    assert fifth.status_code == 200
    sixth = app_d.test_client().post(
        "/auth/login", data={"username": "alice", "password": "wrong-password"}
    )
    assert sixth.status_code == 429
    assert int(sixth.headers["Retry-After"]) >= 1


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("pw_lf", "AuditPass\n2026"),
        ("pw_cr", "AuditPass\r2026"),
        ("pw_crlf", "AuditPass\r\n2026"),
        ("pw_nul", "AuditPass\x002026"),
    ],
)
def test_issue39_registration_rejects_newlines_and_nul_in_password(client, db, username, password):
    response = client.post(
        "/auth/register",
        data={"username": username, "password": password, "role": "Candidate"},
    )
    assert response.status_code == 400
    assert "Password cannot contain line breaks or NUL characters." in response.text
    row = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    assert row is None


def test_issue46_concurrent_login_attempts_cannot_exceed_rate_limit(tmp_path, monkeypatch):
    # 1) Per-user concurrency cap (limit=5): 4 recorded + 2 concurrent -> at most 1 verifies, 1 gets 429.
    app_user = _make_seeded_app(
        tmp_path,
        "issue46_user.sqlite3",
        LOGIN_MAX_FAILURES_PER_USER=5,
        LOGIN_MAX_FAILURES_PER_IP=50,
    )
    for i in range(4):
        resp = app_user.test_client().post(
            "/auth/login", data={"username": "alice", "password": f"WrongPass{i}!"}
        )
        assert resp.status_code == 200

    orig_check = auth.check_password_hash
    entered = threading.Event()
    allow_finish = threading.Event()
    verify_calls = []

    def slow_check(pw_hash, password):
        verify_calls.append(password)
        entered.set()
        allow_finish.wait(timeout=5)
        return orig_check(pw_hash, password)

    monkeypatch.setattr(auth, "check_password_hash", slow_check)
    first_result: list[int] = []

    def first_worker():
        r = app_user.test_client().post(
            "/auth/login", data={"username": "alice", "password": "ConcurrentWrong1!"}
        )
        first_result.append(r.status_code)

    t1 = threading.Thread(target=first_worker)
    t1.start()
    try:
        assert entered.wait(timeout=5), "First login thread did not reach password verification"
        second_resp = app_user.test_client().post(
            "/auth/login", data={"username": "alice", "password": "ConcurrentWrong2!"}
        )
        assert second_resp.status_code == 429
        assert int(second_resp.headers["Retry-After"]) >= 1
        assert second_resp.headers.get("Cache-Control") == "no-store"
    finally:
        allow_finish.set()
        t1.join(timeout=5)

    assert first_result == [200]
    assert len(verify_calls) == 1

    # 2) Per-IP concurrency cap (limit=10): 9 recorded + 2 concurrent on distinct users -> 1 verifies, 1 gets 429.
    monkeypatch.setattr(auth, "check_password_hash", orig_check)
    app_ip = _make_seeded_app(
        tmp_path,
        "issue46_ip.sqlite3",
        LOGIN_MAX_FAILURES_PER_USER=50,
        LOGIN_MAX_FAILURES_PER_IP=10,
    )
    for i in range(9):
        resp = app_ip.test_client().post(
            "/auth/login", data={"username": f"ip_user_{i}", "password": "Wrong!"}
        )
        assert resp.status_code == 200

    entered_ip = threading.Event()
    allow_ip_finish = threading.Event()
    ip_verify_calls = []

    def slow_check_ip(pw_hash, password):
        ip_verify_calls.append(password)
        entered_ip.set()
        allow_ip_finish.wait(timeout=5)
        return orig_check(pw_hash, password)

    monkeypatch.setattr(auth, "check_password_hash", slow_check_ip)
    ip_first_result: list[int] = []

    def first_ip_worker():
        r = app_ip.test_client().post(
            "/auth/login", data={"username": "ip_burst_1", "password": "WrongBurst1!"}
        )
        ip_first_result.append(r.status_code)

    t2 = threading.Thread(target=first_ip_worker)
    t2.start()
    try:
        assert entered_ip.wait(timeout=5), "First per-IP thread did not reach password verification"
        second_ip_resp = app_ip.test_client().post(
            "/auth/login", data={"username": "ip_burst_2", "password": "WrongBurst2!"}
        )
        assert second_ip_resp.status_code == 429
        assert int(second_ip_resp.headers["Retry-After"]) >= 1
        assert second_ip_resp.headers.get("Cache-Control") == "no-store"
    finally:
        allow_ip_finish.set()
        t2.join(timeout=5)

    assert ip_first_result == [200]
    assert len(ip_verify_calls) == 1


def test_issue36_ai_advisor_sanitizes_and_bounds_skill_strings():
    dirty_chars = "\x1b\x07\x7f\u200b\u202e\ufeff"
    dirty_matched = "Python" + dirty_chars + ("M" * 5000)
    dirty_missing = "SQL" + dirty_chars + ("X" * 5000)
    dirty_extra = "Extra" + dirty_chars + ("E" * 5000)

    captured_payloads: list[dict] = []

    def fake_provider(*, messages, model, timeout_seconds):
        user_msg = messages[1]["content"]
        match = re.search(r"<UNTRUSTED_DATA_[0-9a-f]+>\n(.*)\n</UNTRUSTED_DATA_[0-9a-f]+>", user_msg, re.S)
        assert match is not None
        captured_payloads.append(json.loads(match.group(1)))
        return json.dumps(
            {
                "summary": "Safe sanitized explanation.",
                "strengths": ["Overlap verified."],
                "gaps": ["Missing skill noted."],
                "next_steps": ["Study fundamentals."],
            }
        )

    config = {
        "AI_ADVISOR_ENABLED": True,
        "AI_COMPLETION_PROVIDER": fake_provider,
        "LLM_MODEL": "test-model",
        "LLM_API_KEY": "placeholder-key-123456",
        "SECRET_KEY": "placeholder-secret-123456",
    }

    cand_result = generate_candidate_insight(
        config=config,
        candidate_skills=[dirty_matched, dirty_extra],
        job_title="Backend Engineer",
        company_name="Acme",
        job_description="Build services",
        required_skills=[dirty_matched, dirty_missing],
    )
    emp_result = generate_employer_insight(
        config=config,
        job_title="Backend Engineer",
        job_description="Build services",
        required_skills=[dirty_matched, dirty_missing],
        candidate_display_name="Alice",
        candidate_skills=[dirty_matched, dirty_extra],
        application_status="Interviewing",
    )

    assert cand_result.source == "llm"
    assert emp_result.source == "llm"
    assert len(captured_payloads) == 2

    for payload in captured_payloads:
        for field in ("matched_skills", "missing_skills", "extra_candidate_skills"):
            values = payload[field]
            assert len(values) == 1
            item = values[0]
            assert len(item) <= 80
            for forbidden in ("\x1b", "\x07", "\x7f", "\u200b", "\u202e", "\ufeff"):
                assert forbidden not in item


def test_issue48_ai_advisor_output_guard_matches_config_values_case_insensitively(app, client, login, ids):
    secret_placeholder = "MixedCaseSecret9988"
    api_key_placeholder = "AbCdEfGhIjKlMnOp1234"

    for variant in (
        secret_placeholder,
        secret_placeholder.upper(),
        secret_placeholder.lower(),
        secret_placeholder.swapcase(),
    ):
        assert _contains_leak_or_injection_artifact(
            [f"Summary {variant}"],
            nonce="0123456789abcdef",
            secrets_to_guard=[secret_placeholder],
        )
        raw = json.dumps({"summary": variant, "strengths": [], "gaps": [], "next_steps": []})
        assert (
            _validate_structured_output(
                raw, nonce="0123456789abcdef", secrets_to_guard=[secret_placeholder]
            )
            is None
        )

    app.config["SECRET_KEY"] = "abcdef0123456789abcdef0123456789"
    app.config["AI_ADVISOR_ENABLED"] = True
    app.config["LLM_API_KEY"] = api_key_placeholder
    app.config["AI_COMPLETION_PROVIDER"] = lambda **_: json.dumps(
        {
            "summary": f"Summary {app.config['SECRET_KEY'].upper()}",
            "strengths": [f"Note {api_key_placeholder.lower()}"],
            "gaps": [],
            "next_steps": [],
        }
    )

    login("bob")
    resp = client.post(f"/candidate/jobs/{ids['backend']}/ai-insight")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Offline deterministic fallback" in body
    assert app.config["SECRET_KEY"].upper() not in body
    assert api_key_placeholder.lower() not in body


def test_issue37_4301_digit_url_id_preserves_auth_role_ownership_and_404(client, login):
    huge_id = "9" * 4301

    # Unauthenticated -> 302 to /auth/login (not 500)
    unauth = client.get(f"/candidate/jobs/{huge_id}")
    assert unauth.status_code == 302
    assert unauth.headers["Location"] == "/auth/login"

    # Wrong role (employer accessing candidate job) -> 403 (not 500)
    assert login("acme").status_code == 302
    assert client.get(f"/candidate/jobs/{huge_id}").status_code == 403
    assert client.get(f"/employer/jobs/{huge_id}/applicants").status_code == 404

    # Authorized candidate: missing job -> 404, non-owner resume -> 403, wrong role employer route -> 403
    client.post("/auth/logout")
    assert login("bob").status_code == 302
    assert client.get(f"/candidate/jobs/{huge_id}").status_code == 404
    assert client.get(f"/candidate/resume/{huge_id}").status_code == 403
    assert client.get(f"/employer/jobs/{huge_id}/applicants").status_code == 403

    # Leading-zero 4,301+ digit path segment also avoids ValueError
    assert client.get(f"/candidate/jobs/{'0' * 4301}").status_code == 404


@pytest.mark.parametrize(
    "ims_header",
    [
        "Fri, 01 Jan 9999999999 00:00:00 GMT",
        "Fri, 01 Jan 2020 00:00:00 +9999999999999",
        "Sun, 06 Nov 99999 08:49:37 GMT",
        "Mon, 01 Jan 10000 00:00:00 GMT",
        "Fri, 01 Jan 2020 00:00:00 GMT",
    ],
)
def test_issue38_out_of_range_if_modified_since_returns_200_for_static(client, ims_header):
    resp = client.get("/static/style.css", headers={"If-Modified-Since": ims_header})
    assert resp.status_code == 200
    assert len(resp.data) > 0


def _wsgi_get(app, path: str, host: str) -> tuple[int, dict[str, str], bytes]:
    environ = EnvironBuilder(path=path, method="GET").get_environ()
    environ["HTTP_HOST"] = host
    app_iter, status, headers = run_wsgi_app(app, environ, buffered=True)
    status_code = int(status.split(" ", 1)[0])
    body = b"".join(app_iter)
    header_map = {k.lower(): v for k, v in headers}
    return status_code, header_map, body


def test_issue41_out_of_range_host_port_returns_400_not_500(app):
    for path in ("/candidate", "/employer"):
        status_bad, _, _ = _wsgi_get(app, path, "127.0.0.1:99999")
        assert status_bad == 400
        status_alpha, _, _ = _wsgi_get(app, path, "127.0.0.1:abc")
        assert status_alpha == 400
        status_ipv6, _, _ = _wsgi_get(app, path, "[::1]:99999")
        assert status_ipv6 == 400

        status_valid, hdrs_valid, _ = _wsgi_get(app, path, "127.0.0.1:8080")
        assert status_valid == 308
        assert hdrs_valid["location"] == f"http://127.0.0.1:8080{path}/"


def test_issue47_search_nul_byte_does_not_truncate_like_pattern(client, login):
    login("bob")

    for raw_query in ("%00NO_SUCH_JOB_ZZZZZ", "Engineer%00NO_SUCH_JOB_ZZZZZ"):
        resp = client.get(f"/candidate/search?q={raw_query}")
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert "0 result(s)" in body
        assert "Backend Engineer" not in body

    control = client.get("/candidate/search?q=Backend")
    assert control.status_code == 200
    assert "Backend Engineer" in control.get_data(as_text=True)


def test_issue53_ineligible_candidate_gets_uniform_409_regardless_of_slot_id(client, login, db, ids):
    acme_slot = db.execute(
        "SELECT id FROM interview_slots WHERE employer_id = ? LIMIT 1",
        (ids["acme"],),
    ).fetchone()["id"]
    with transaction(db):
        beta_slot = db.execute(
            """
            INSERT INTO interview_slots(job_id, employer_id, start_at, end_at)
            VALUES (?, ?, '2099-05-01T10:00:00+00:00', '2099-05-01T10:30:00+00:00')
            """,
            (ids["open_role"], ids["beta"]),
        ).lastrowid

    login("alice")
    # alice_backend is Pending under acme; test own-employer slot, other-employer slot, nonexistent slot
    for status in ("Pending", "Rejected"):
        with transaction(db):
            db.execute(
                "UPDATE applications SET status = ? WHERE id = ?",
                (status, ids["alice_backend"]),
            )
        for target_slot in (acme_slot, beta_slot, 99999):
            resp = client.post(f"/candidate/applications/{ids['alice_backend']}/book/{target_slot}")
            assert resp.status_code == 409, f"Expected 409 for status={status}, slot={target_slot}"


@pytest.mark.parametrize(
    ("method", "path_template", "trigger_sql", "update_sql", "id_key", "old_text", "new_text"),
    [
        (
            "GET",
            "/candidate/jobs/{backend}",
            "SELECT skills_json FROM candidate_profiles",
            """UPDATE candidate_profiles SET skills_json = '["Zircon"]' WHERE user_id = ?""",
            "bob",
            '<div class="score">50<span>%</span></div>',
            '<div class="score">0<span>%</span></div>',
        ),
        (
            "POST",
            "/candidate/jobs/{backend}/ai-insight",
            "SELECT skills_json FROM candidate_profiles",
            """UPDATE candidate_profiles SET skills_json = '["Zircon"]' WHERE user_id = ?""",
            "bob",
            '<div class="score">50<span>%</span></div>',
            '<div class="score">0<span>%</span></div>',
        ),
        (
            "GET",
            "/candidate/search?q=Backend",
            "FROM jobs AS j",
            """UPDATE jobs SET required_skills_json = '["Zircon"]' WHERE id = ?""",
            "backend",
            '<div class="score">50<span>%</span></div>',
            '<div class="score">0<span>%</span></div>',
        ),
    ],
)
def test_issue54_candidate_detail_search_and_insight_use_single_read_snapshot(
    app, client, login, db, ids, method, path_template, trigger_sql, update_sql, id_key, old_text, new_text
):
    login("bob")
    path = path_template.format(**ids)
    changes = []

    with closing(sqlite3.connect(app.config["DATABASE"], isolation_level=None)) as writer:
        def commit_between_reads(sql):
            if trigger_sql in sql and not changes:
                changes.append(writer.execute(update_sql, (ids[id_key],)).rowcount)

        db.set_trace_callback(commit_between_reads)
        try:
            response = client.open(path, method=method)
        finally:
            db.set_trace_callback(None)

    assert changes == [1]
    assert response.status_code == 200
    assert old_text in response.text
    assert new_text not in response.text
    assert not db.in_transaction

    refreshed = client.open(path, method=method)
    assert refreshed.status_code == 200
    assert new_text in refreshed.text
