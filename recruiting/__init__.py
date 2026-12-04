from __future__ import annotations

import hmac
import os
import secrets
import sqlite3
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, session
from werkzeug.http import parse_date
from werkzeug.routing import IntegerConverter

from . import db
from .demo_guard import WRITE_METHODS, install_demo_guard
from .forms import FormRequest


APP_TZ = ZoneInfo("Asia/Shanghai")


class ASCIIIntegerConverter(IntegerConverter):
    regex = r"[0-9]+"

    def to_python(self, value: str) -> int:
        stripped = value.lstrip("0") or "0"
        if len(stripped) > 19:
            return db.SQLITE_MAX_INT + 1
        return super().to_python(stripped)


def _is_valid_http_host(host: str) -> bool:
    if not host:
        return True
    if any(ch in host for ch in ("\r", "\n", "\x00", "/", "\\", "?", "#", "@", " ", "\t")):
        return False
    try:
        parsed = urlsplit(f"http://{host}")
        _ = parsed.port
    except (ValueError, OverflowError):
        return False
    return bool(parsed.hostname)


class _RequestSanitizerMiddleware:
    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        host = environ.get("HTTP_HOST")
        if host and not _is_valid_http_host(host):
            response = Response(
                "Invalid Host header.",
                status=400,
                mimetype="text/plain",
                headers={
                    "X-Content-Type-Options": "nosniff",
                    "X-Frame-Options": "DENY",
                    "Referrer-Policy": "strict-origin-when-cross-origin",
                },
            )
            return response(environ, start_response)

        for header_key in ("HTTP_IF_MODIFIED_SINCE", "HTTP_IF_UNMODIFIED_SINCE"):
            raw_date = environ.get(header_key)
            if raw_date:
                try:
                    parse_date(raw_date)
                except (OverflowError, ValueError, TypeError):
                    environ.pop(header_key, None)

        return self.wsgi_app(environ, start_response)


def get_csrf_token() -> str:
    token = session.get("_csrf_token")
    if not isinstance(token, str) or not token:
        token = session["_csrf_token"] = secrets.token_urlsafe(32)
    return token


def _as_local_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Timestamp has no timezone")
    return parsed.astimezone(APP_TZ)


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    app.url_map.converters["int"] = ASCIIIntegerConverter
    app.request_class = FormRequest
    default_db = Path(os.environ.get("DATABASE_PATH", Path(app.instance_path) / "recruiting.sqlite3"))
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        DATABASE=str(default_db),
        MAX_CONTENT_LENGTH=int(os.environ.get("MAX_CONTENT_LENGTH", str(2 * 1024 * 1024))),
        DEMO_MODE=os.environ.get("DEMO_MODE", "").strip().lower() in {"1", "true", "yes", "on"},
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "").strip().lower()
        in {"1", "true", "yes", "on"},
        LOGIN_MAX_FAILURES_PER_USER=int(os.environ.get("LOGIN_MAX_FAILURES_PER_USER", "5")),
        LOGIN_MAX_FAILURES_PER_IP=int(os.environ.get("LOGIN_MAX_FAILURES_PER_IP", "10")),
        LOGIN_RATE_LIMIT_WINDOW_SECONDS=int(os.environ.get("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "300")),
        DEMO_LOGIN_PER_MINUTE=int(os.environ.get("DEMO_LOGIN_PER_MINUTE", "20")),
        DEMO_REGISTER_PER_MINUTE=int(os.environ.get("DEMO_REGISTER_PER_MINUTE", "8")),
        DEMO_WRITE_PER_MINUTE=int(os.environ.get("DEMO_WRITE_PER_MINUTE", "60")),
        DEMO_AI_PER_MINUTE=int(os.environ.get("DEMO_AI_PER_MINUTE", "6")),
        DEMO_MAX_USERS=int(os.environ.get("DEMO_MAX_USERS", "100")),
        DEMO_MAX_JOBS=int(os.environ.get("DEMO_MAX_JOBS", "300")),
        DEMO_MAX_APPLICATIONS=int(os.environ.get("DEMO_MAX_APPLICATIONS", "2000")),
        DEMO_MAX_SLOTS=int(os.environ.get("DEMO_MAX_SLOTS", "1000")),
        DEMO_MAX_REQUEST_BYTES=int(os.environ.get("DEMO_MAX_REQUEST_BYTES", "65536")),
        AI_ADVISOR_ENABLED=os.environ.get("AI_ADVISOR_ENABLED", "").strip().lower()
        in {"1", "true", "yes", "on"},
        LLM_API_BASE_URL=os.environ.get("LLM_API_BASE_URL", "").strip(),
        LLM_API_KEY=os.environ.get("LLM_API_KEY", "").strip(),
        LLM_MODEL=os.environ.get("LLM_MODEL", "mimo-v2.6-pro").strip() or "mimo-v2.6-pro",
        LLM_TIMEOUT_SECONDS=float(os.environ.get("LLM_TIMEOUT_SECONDS", "8")),
        AI_COMPLETION_PROVIDER=None,
    )
    if test_config:
        app.config.update(test_config)
    app.config["MAX_FORM_MEMORY_SIZE"] = app.config["MAX_CONTENT_LENGTH"]

    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
    db.init_app(app)

    from .auth import bp as auth_bp, init_login_rate_limiter
    from .candidate import bp as candidate_bp
    from .employer import bp as employer_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(candidate_bp)
    app.register_blueprint(employer_bp)
    init_login_rate_limiter(app)
    install_demo_guard(app)

    @app.before_request
    def enforce_demo_https():
        forwarded_proto = request.headers.get("X-Forwarded-Proto", "").lower()
        cf_visitor = request.headers.get("CF-Visitor", "").replace(" ", "").lower()
        if app.config["DEMO_MODE"] and (
            forwarded_proto == "http" or '"scheme":"http"' in cf_visitor
        ):
            return redirect(request.url.replace("http://", "https://", 1), code=308)

    @app.context_processor
    def inject_csrf_token():
        return {"csrf_token": get_csrf_token}

    @app.before_request
    def validate_csrf_token():
        if request.method not in WRITE_METHODS or g.user is None:
            return

        submitted = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
        expected = session.get("_csrf_token")
        if (
            isinstance(submitted, str) and submitted
            and isinstance(expected, str) and expected
            and hmac.compare_digest(submitted.encode("utf-8"), expected.encode("utf-8"))
        ):
            return

        # Rendering the error must neither initialize a token nor consume flashes.
        g.csrf_rejected = True
        abort(403, description="Invalid or missing CSRF token")

    @app.get("/")
    def home():
        return render_template("home.html")

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True)

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'self'",
        )
        if g.get("user") is not None or request.endpoint in {"auth.login", "auth.register", "auth.logout"}:
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.template_filter("localtime")
    def localtime(value: str | None) -> str:
        if not value:
            return "—"
        try:
            return _as_local_datetime(value).strftime("%Y-%m-%d %H:%M")
        except (ValueError, OverflowError):
            return value

    @app.template_filter("localrange")
    def localrange(start: str | None, end: str | None = None) -> str:
        if not start:
            return "Not booked"
        try:
            local_start = _as_local_datetime(start)
            if not end:
                start_text = local_start.strftime("%Y-%m-%d %H:%M")
                return f"{start_text} (Asia/Shanghai)"
            local_end = _as_local_datetime(end)
            time_format = "%H:%M:%S" if local_start.second or local_end.second else "%H:%M"
            date_format = "%Y-%m-%d "
            start_text = local_start.strftime(date_format + time_format)
            end_format = time_format if local_start.date() == local_end.date() else date_format + time_format
            end_text = local_end.strftime(end_format)
        except (ValueError, OverflowError):
            return f"{start}–{end}" if end else start
        return f"{start_text}–{end_text} (Asia/Shanghai)"

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    @app.errorhandler(413)
    @app.errorhandler(429)
    def http_error(error):
        return render_template(
            "error.html",
            status=error.code,
            message=getattr(error, "description", "") or error.name,
        ), error.code

    @app.errorhandler(sqlite3.OperationalError)
    def sqlite_operational_error(error):
        message = str(error).lower()
        if "locked" not in message and "busy" not in message:
            raise error
        return (
            render_template(
                "error.html",
                status=503,
                message="Service Unavailable. Please try again shortly.",
            ),
            503,
            {"Retry-After": "1"},
        )

    with app.app_context():
        db.init_db()

    app.wsgi_app = _RequestSanitizerMiddleware(app.wsgi_app)
    return app
