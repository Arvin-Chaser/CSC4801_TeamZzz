from __future__ import annotations

import pytest

from recruiting import auth, create_app
from recruiting.db import get_db, reset_db
from recruiting.seed import DEMO_PASSWORD, seed_demo_data


def _seeded_app(tmp_path, **overrides):
    config = {
        "TESTING": True,
        "DATABASE": str(tmp_path / "rate.sqlite3"),
        "SECRET_KEY": "rate-limit-test-secret",
        "DEMO_MODE": False,
        "LOGIN_MAX_FAILURES_PER_USER": 3,
        "LOGIN_MAX_FAILURES_PER_IP": 5,
        "LOGIN_RATE_LIMIT_WINDOW_SECONDS": 300,
    }
    config.update(overrides)
    app = create_app(config)
    with app.app_context():
        reset_db()
        seed_demo_data(get_db())
    return app


@pytest.mark.parametrize("username", ["alice", "no-such-user"])
def test_per_username_limit_blocks_existing_and_unknown_identically(tmp_path, username):
    app = _seeded_app(tmp_path, LOGIN_MAX_FAILURES_PER_USER=3, LOGIN_MAX_FAILURES_PER_IP=20)
    client = app.test_client()

    for _ in range(3):
        resp = client.post("/auth/login", data={"username": username, "password": "wrong-password"})
        assert resp.status_code == 200
        assert resp.headers.get("Cache-Control") == "no-store"

    blocked = client.post("/auth/login", data={"username": username.upper(), "password": "wrong-password"})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.headers.get("Cache-Control") == "no-store"


def test_per_ip_limit_not_reset_by_valid_login_to_another_account(tmp_path):
    app = _seeded_app(tmp_path, LOGIN_MAX_FAILURES_PER_USER=3, LOGIN_MAX_FAILURES_PER_IP=4)

    # Round 1: 2 failed attempts from this IP, then 1 valid login as bob.
    # Valid login clears only bob's user counter and must NOT reset the per-IP counter.
    for k in range(2):
        resp = app.test_client().post(
            "/auth/login",
            data={"username": f"victim_0_{k}", "password": "wrong-password"},
        )
        assert resp.status_code == 200

    ok = app.test_client().post(
        "/auth/login",
        data={"username": "bob", "password": DEMO_PASSWORD},
    )
    assert ok.status_code == 302

    # Round 2: 2 more failed attempts bring the IP total to 4 (the configured limit).
    for k in range(2):
        resp = app.test_client().post(
            "/auth/login",
            data={"username": f"victim_1_{k}", "password": "wrong-password"},
        )
        assert resp.status_code == 200

    # 5th attempt from the same IP must return 429 (proving bob's login did not reset IP count).
    blocked = app.test_client().post(
        "/auth/login",
        data={"username": "victim_final", "password": "wrong-password"},
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_default_mode_ignores_spoofed_proxy_headers(tmp_path):
    app = _seeded_app(tmp_path, DEMO_MODE=False, LOGIN_MAX_FAILURES_PER_USER=20, LOGIN_MAX_FAILURES_PER_IP=3)
    client = app.test_client()

    for idx in range(3):
        resp = client.post(
            "/auth/login",
            data={"username": f"target_{idx}", "password": "wrong-password"},
            headers={
                "X-Forwarded-For": f"198.51.100.{idx + 1}",
                "CF-Connecting-IP": f"203.0.113.{idx + 1}",
            },
        )
        assert resp.status_code == 200

    blocked = client.post(
        "/auth/login",
        data={"username": "target_final", "password": "wrong-password"},
        headers={
            "X-Forwarded-For": "198.51.100.99",
            "CF-Connecting-IP": "203.0.113.99",
        },
    )
    assert blocked.status_code == 429


def test_success_clears_user_bucket_and_window_expiry_unblocks(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(auth, "monotonic", lambda: clock[0])

    app = _seeded_app(
        tmp_path,
        LOGIN_MAX_FAILURES_PER_USER=2,
        LOGIN_MAX_FAILURES_PER_IP=10,
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=60,
    )

    # 1 failure + 1 success clears alice's user bucket so she gets fresh attempts later.
    assert app.test_client().post("/auth/login", data={"username": "alice", "password": "bad"}).status_code == 200
    assert app.test_client().post("/auth/login", data={"username": "alice", "password": DEMO_PASSWORD}).status_code == 302

    # Two consecutive failures now trigger 429 on the 3rd (using anonymous clients).
    assert app.test_client().post("/auth/login", data={"username": "alice", "password": "bad"}).status_code == 200
    assert app.test_client().post("/auth/login", data={"username": "alice", "password": "bad"}).status_code == 200
    blocked = app.test_client().post("/auth/login", data={"username": "alice", "password": DEMO_PASSWORD})
    assert blocked.status_code == 429

    # Advancing monotonic clock past the 60s window allows sign-in again.
    clock[0] += 61.0
    unblocked = app.test_client().post("/auth/login", data={"username": "alice", "password": DEMO_PASSWORD})
    assert unblocked.status_code == 302


def test_authenticated_pages_set_cache_control_no_store(client, login):
    login("alice")
    resp = client.get("/candidate/")
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"
