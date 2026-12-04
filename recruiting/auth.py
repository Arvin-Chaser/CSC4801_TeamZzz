from __future__ import annotations

import math
import secrets
import sqlite3
from collections import deque
from datetime import datetime, timezone
from functools import wraps
from threading import Lock
from time import monotonic

from flask import Blueprint, Flask, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db, is_valid_db_id, transaction
from .forms import form_text
from .services import iso_utc, utc_now

bp = Blueprint("auth", __name__, url_prefix="/auth")
ROLES = ("Candidate", "Employer")
DUMMY_PASSWORD_HASH = generate_password_hash("dummy-timing-parity-sentinel-not-a-user-password")
_MAX_TRACKED_KEYS = 4096


def init_login_rate_limiter(app: Flask) -> None:
    app.extensions["login_rate_limiter"] = {
        "lock": Lock(),
        "state": {},
        "in_flight": {},
    }


def _login_limiter() -> tuple[Lock, dict[tuple[str, str], deque[float]], dict[tuple[str, str], int]]:
    store = current_app.extensions.get("login_rate_limiter")
    if store is None:
        init_login_rate_limiter(current_app)
        store = current_app.extensions["login_rate_limiter"]
    in_flight = store.setdefault("in_flight", {})
    return store["lock"], store["state"], in_flight


def _login_client_ip() -> str:
    if current_app.config.get("DEMO_MODE"):
        forwarded = (request.headers.get("CF-Connecting-IP") or "").strip()
        if forwarded:
            return forwarded
    return request.remote_addr or "unknown"


def _login_rate_config() -> tuple[int, int, int]:
    max_user = int(current_app.config.get("LOGIN_MAX_FAILURES_PER_USER", 5))
    max_ip = int(current_app.config.get("LOGIN_MAX_FAILURES_PER_IP", 10))
    window = int(current_app.config.get("LOGIN_RATE_LIMIT_WINDOW_SECONDS", 300))
    return max_user, max_ip, window


def _prune_bucket(entries: deque[float], cutoff: float) -> None:
    while entries and entries[0] <= cutoff:
        entries.popleft()


def _login_rate_checks(client_ip: str, username: str) -> tuple[list[tuple[tuple[str, str], int]], int]:
    max_user, max_ip, window = _login_rate_config()
    if window <= 0:
        return [], window
    # Usernames in SQLite are exact/case-sensitive, so key per-user buckets by trimmed username.
    normalized_user = username.strip()
    checks: list[tuple[tuple[str, str], int]] = []
    if max_ip > 0:
        checks.append((("ip", client_ip), max_ip))
    if max_user > 0 and normalized_user:
        checks.append((("user", normalized_user), max_user))
    return checks, window


def _check_login_rate_limit(client_ip: str, username: str) -> int | None:
    checks, window = _login_rate_checks(client_ip, username)
    if not checks:
        return None
    now = monotonic()
    cutoff = now - window

    lock, state, in_flight = _login_limiter()
    retry_after = 0
    with lock:
        for key, limit in checks:
            entries = state.get(key)
            if entries:
                _prune_bucket(entries, cutoff)
                if not entries:
                    state.pop(key, None)
                    entries = None
            recorded = len(entries) if entries else 0
            pending = in_flight.get(key, 0)
            if recorded + pending >= limit:
                remaining = math.ceil(entries[0] + window - now) if entries else 1
                retry_after = max(retry_after, max(1, remaining))
    return retry_after or None


def _acquire_login_slot(client_ip: str, username: str) -> tuple[int | None, list[tuple[str, str]]]:
    checks, window = _login_rate_checks(client_ip, username)
    if not checks:
        return None, []
    now = monotonic()
    cutoff = now - window

    lock, state, in_flight = _login_limiter()
    retry_after = 0
    with lock:
        for key, limit in checks:
            entries = state.get(key)
            if entries:
                _prune_bucket(entries, cutoff)
                if not entries:
                    state.pop(key, None)
                    entries = None
            recorded = len(entries) if entries else 0
            pending = in_flight.get(key, 0)
            if recorded + pending >= limit:
                remaining = math.ceil(entries[0] + window - now) if entries else 1
                retry_after = max(retry_after, max(1, remaining))
        if retry_after > 0:
            return retry_after, []
        reserved_keys = [key for key, _ in checks]
        for key in reserved_keys:
            in_flight[key] = in_flight.get(key, 0) + 1
        return None, reserved_keys


def _release_login_slot(
    reserved_keys: list[tuple[str, str]],
    *,
    username: str,
    failed: bool,
    succeeded: bool,
) -> None:
    _, _, window = _login_rate_config()
    now = monotonic()
    cutoff = now - window
    normalized_user = username.strip()

    lock, state, in_flight = _login_limiter()
    with lock:
        if failed and window > 0:
            for key in reserved_keys:
                entries = state.setdefault(key, deque())
                _prune_bucket(entries, cutoff)
                entries.append(now)
            if len(state) > _MAX_TRACKED_KEYS:
                stale_keys = [
                    k for k, vals in state.items() if not vals or vals[-1] <= cutoff
                ]
                for k in stale_keys:
                    state.pop(k, None)
        elif succeeded and normalized_user:
            # Only reset the authenticated username bucket; never clear the per-IP counter
            # so a valid login to another account cannot reset IP-level password-spraying limits.
            state.pop(("user", normalized_user), None)

        for key in reserved_keys:
            remaining_pending = in_flight.get(key, 0) - 1
            if remaining_pending > 0:
                in_flight[key] = remaining_pending
            else:
                in_flight.pop(key, None)


def _record_login_failure(client_ip: str, username: str) -> None:
    checks, window = _login_rate_checks(client_ip, username)
    if not checks:
        return
    now = monotonic()
    cutoff = now - window
    keys = [key for key, _ in checks]

    lock, state, _ = _login_limiter()
    with lock:
        for key in keys:
            entries = state.setdefault(key, deque())
            _prune_bucket(entries, cutoff)
            entries.append(now)
        if len(state) > _MAX_TRACKED_KEYS:
            stale_keys = [
                k for k, vals in state.items() if not vals or vals[-1] <= cutoff
            ]
            for k in stale_keys:
                state.pop(k, None)


def _clear_user_login_failures(username: str) -> None:
    # Only reset the authenticated username bucket; never clear the per-IP counter
    # so a valid login to another account cannot reset IP-level password-spraying limits.
    normalized_user = username.strip()
    if not normalized_user:
        return
    lock, state, _ = _login_limiter()
    with lock:
        state.pop(("user", normalized_user), None)


@bp.before_app_request
def load_logged_in_user() -> None:
    user_id = session.get("user_id")
    session_id = session.get("session_id")
    g.user = None
    if "user_id" not in session and "session_id" not in session:
        return
    if is_valid_db_id(user_id) and isinstance(session_id, str) and session_id:
        g.user = get_db().execute(
            """
            SELECT u.id, u.username, u.role
            FROM users AS u
            JOIN user_sessions AS s ON s.user_id = u.id
            WHERE s.session_id = ? AND s.user_id = ? AND s.revoked_at IS NULL
            """,
            (session_id, user_id),
        ).fetchone()
    if g.user is None:
        session.clear()


def _revoke_session(db, session_id: str, revoked_at: str) -> None:
    db.execute(
        "UPDATE user_sessions SET revoked_at = ? WHERE session_id = ? AND revoked_at IS NULL",
        (revoked_at, session_id),
    )


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)

    return wrapped


def role_required(role: str):
    if role not in ROLES:
        raise ValueError("Unknown role")

    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if g.user is None:
                return redirect(url_for("auth.login"))
            if g.user["role"] != role:
                abort(403, description=f"{role} role required")
            return view(*args, **kwargs)

        return wrapped

    return decorator


@bp.route("/register", methods=("GET", "POST"))
def register():
    if request.method == "POST":
        username = form_text("username").strip()
        password = request.form.get("password", "")
        role = request.form.get("role", "")
        error = None
        if not username:
            error = "Username is required."
        elif len(username) > 80:
            error = "Username is too long."
        elif "\r" in password or "\n" in password or "\x00" in password:
            flash("Password cannot contain line breaks or NUL characters.", "error")
            return render_template("auth/register.html", roles=ROLES), 400
        elif sum(1 for ch in password if not ch.isspace()) < 8:
            error = "Password must be at least 8 non-whitespace characters."
        elif len(password) > 128:
            error = "Password must be at most 128 characters."
        elif role not in ROLES:
            error = "Role must be Candidate or Employer."

        if error is None:
            db = get_db()
            try:
                with transaction(db):
                    cursor = db.execute(
                        """
                        INSERT INTO users(username, password_hash, role, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            username,
                            generate_password_hash(password, method="scrypt"),
                            role,
                            datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        ),
                    )
                    user_id = int(cursor.lastrowid)
                    if role == "Candidate":
                        db.execute(
                            """
                            INSERT INTO candidate_profiles(user_id, display_name, skills_json, resume_text)
                            VALUES (?, ?, '[]', '')
                            """,
                            (user_id, username),
                        )
                    else:
                        db.execute(
                            """
                            INSERT INTO company_profiles(user_id, company_name, description)
                            VALUES (?, ?, '')
                            """,
                            (user_id, username),
                        )
            except sqlite3.IntegrityError:
                error = "Username already registered."
            else:
                flash("Registration complete. Please log in.", "success")
                return redirect(url_for("auth.login"))

        flash(error, "error")

    return render_template("auth/register.html", roles=ROLES)


@bp.route("/login", methods=("GET", "POST"))
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        client_ip = _login_client_ip()
        retry_after, reserved_keys = _acquire_login_slot(client_ip, username)
        if retry_after is not None:
            return (
                render_template(
                    "error.html",
                    status=429,
                    message="Too many failed login attempts. Please wait and try again.",
                ),
                429,
                {"Retry-After": str(retry_after), "Cache-Control": "no-store"},
            )

        db = None
        user = None
        login_succeeded = False
        record_failure = False
        try:
            db = get_db()
            user = db.execute(
                "SELECT id, username, password_hash, role FROM users WHERE username = ?",
                (username,),
            ).fetchone()

            candidate_hash = user["password_hash"] if user is not None else DUMMY_PASSWORD_HASH
            password_ok = check_password_hash(candidate_hash, password)
            if user is None or not password_ok:
                record_failure = True
            else:
                login_succeeded = True
        finally:
            _release_login_slot(
                reserved_keys,
                username=username,
                failed=record_failure,
                succeeded=login_succeeded,
            )

        if not login_succeeded:
            flash("Invalid username or password.", "error")
        else:
            old_session_id = session.get("session_id")
            with transaction(db, immediate=True):
                now = iso_utc(utc_now())
                if isinstance(old_session_id, str) and old_session_id:
                    _revoke_session(db, old_session_id, now)
                sid = secrets.token_urlsafe(32)
                db.execute(
                    "INSERT INTO user_sessions(session_id, user_id, created_at) VALUES (?, ?, ?)",
                    (sid, user["id"], now),
                )
            session.clear()
            session["user_id"] = user["id"]
            session["session_id"] = sid
            session["_csrf_token"] = secrets.token_urlsafe(32)
            destination = "candidate.dashboard" if user["role"] == "Candidate" else "employer.dashboard"
            return redirect(url_for(destination))

    return render_template("auth/login.html")


@bp.post("/logout")
@login_required
def logout():
    session_id = session.get("session_id")
    if isinstance(session_id, str) and session_id:
        db = get_db()
        with transaction(db, immediate=True):
            _revoke_session(db, session_id, iso_utc(utc_now()))
    session.clear()
    return redirect(url_for("home"))
