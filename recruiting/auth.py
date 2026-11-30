from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime, timezone
from functools import wraps

from flask import Blueprint, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db, is_valid_db_id, transaction
from .services import iso_utc, utc_now

bp = Blueprint("auth", __name__, url_prefix="/auth")
ROLES = ("Candidate", "Employer")
DUMMY_PASSWORD_HASH = generate_password_hash("dummy-timing-parity-sentinel-not-a-user-password")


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
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        role = request.form.get("role", "")
        error = None
        if not username:
            error = "Username is required."
        elif len(username) > 80:
            error = "Username is too long."
        elif len(password) < 8 or not password.strip():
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
        db = get_db()
        user = db.execute(
            "SELECT id, username, password_hash, role FROM users WHERE username = ?",
            (username,),
        ).fetchone()

        candidate_hash = user["password_hash"] if user is not None else DUMMY_PASSWORD_HASH
        password_ok = check_password_hash(candidate_hash, password)
        if user is None or not password_ok:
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
