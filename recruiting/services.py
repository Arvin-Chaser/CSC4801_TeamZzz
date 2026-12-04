from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import APP_TZ
from .db import is_valid_db_id, transaction


VALID_STATUSES = ("Pending", "Interviewing", "Rejected", "Accepted")
ISO_DATE = re.compile(r"^[0-9]{4}(?:-?W[0-9]{2}(?:-?[0-9])?|-?[0-9]{2}-?[0-9]{2})")
ISO_OFFSET = re.compile(r"[+-][0-9]{2}(?::?([0-9]{2}))?(?::?([0-9]{2}))?([.,][0-9]+)?$")


@dataclass
class DomainError(Exception):
    message: str
    status_code: int

    def __str__(self) -> str:
        return self.message


class NotFoundError(DomainError):
    def __init__(self, message: str):
        super().__init__(message, 404)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_local_datetime(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise DomainError("Invalid date/time", 400)
    value = value.strip()
    date = ISO_DATE.match(value)
    if date and (offset := ISO_OFFSET.search(value, date.end() + 1)):
        minutes, seconds, fraction = offset.groups()
        if int(minutes or 0) >= 60 or int(seconds or 0) >= 60 or fraction:
            raise DomainError("Invalid date/time", 400)
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=APP_TZ)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise DomainError("Invalid date/time", 400) from None


def apply_to_job(conn, candidate_id: int, job_id: int, *, now=None) -> int:
    if not is_valid_db_id(job_id):
        raise NotFoundError("Job not found")
    if not is_valid_db_id(candidate_id):
        raise NotFoundError("Candidate not found")
    try:
        with transaction(conn, immediate=True):
            current_now = (now or utc_now()).astimezone(timezone.utc)
            job = conn.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                raise NotFoundError("Job not found")
            existing = conn.execute(
                "SELECT 1 FROM applications WHERE candidate_id = ? AND job_id = ?",
                (candidate_id, job_id),
            ).fetchone()
            if existing is not None:
                raise DomainError("You have already applied to this job", 409)
            cursor = conn.execute(
                """
                INSERT INTO applications(candidate_id, job_id, status, created_at)
                VALUES (?, ?, 'Pending', ?)
                """,
                (candidate_id, job_id, iso_utc(current_now)),
            )
            return int(cursor.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise DomainError("You have already applied to this job", 409) from exc


def create_slot(
    conn, employer_id: int, job_id: int, start_at: datetime | str, end_at: datetime | str, *, now=None,
) -> int:
    if not is_valid_db_id(job_id):
        raise NotFoundError("Job not found")
    with transaction(conn, immediate=True):
        owned_job(conn, employer_id, job_id)

        if isinstance(start_at, str):
            start_at = parse_local_datetime(start_at)
        if isinstance(end_at, str):
            end_at = parse_local_datetime(end_at)
        if start_at.tzinfo is None or end_at.tzinfo is None:
            raise DomainError("Timezone-aware times are required", 400)
        try:
            start_utc = start_at.astimezone(timezone.utc)
            end_utc = end_at.astimezone(timezone.utc)
            start_utc.astimezone(APP_TZ)
            end_utc.astimezone(APP_TZ)
        except (ValueError, OverflowError):
            raise DomainError("Invalid date/time", 400) from None
        if end_utc <= start_utc:
            raise DomainError("End time must be after start time", 400)
        if end_utc - start_utc != timedelta(minutes=30):
            raise DomainError("Interview slots must be exactly 30 minutes", 400)
        start_stored = start_utc.replace(microsecond=0)
        end_stored = end_utc.replace(microsecond=0)
        if end_stored - start_stored != timedelta(minutes=30):
            raise DomainError("Interview slots must be exactly 30 minutes", 400)
        current_now = (now or utc_now()).astimezone(timezone.utc)
        if start_stored <= current_now:
            raise DomainError("Interview slots must be in the future", 400)

        start_text, end_text = iso_utc(start_stored), iso_utc(end_stored)
        overlap = conn.execute(
            """
            SELECT 1 FROM interview_slots
            WHERE employer_id = ?
              AND replace(start_at, 'Z', '+00:00') < ?
              AND replace(end_at, 'Z', '+00:00') > ?
            LIMIT 1
            """,
            (employer_id, end_text, start_text),
        ).fetchone()
        if overlap:
            raise DomainError("Interview slot overlaps existing availability", 409)

        cursor = conn.execute(
            """
            INSERT INTO interview_slots(job_id, employer_id, start_at, end_at)
            VALUES (?, ?, ?, ?)
            """,
            (job_id, employer_id, start_text, end_text),
        )
        return int(cursor.lastrowid)


def delete_slot(conn, employer_id: int, slot_id: int) -> None:
    if not is_valid_db_id(slot_id):
        raise NotFoundError("Interview slot not found")
    with transaction(conn, immediate=True):
        slot = conn.execute(
            "SELECT id, employer_id FROM interview_slots WHERE id = ?",
            (slot_id,),
        ).fetchone()
        if slot is None:
            raise NotFoundError("Interview slot not found")
        if slot["employer_id"] != employer_id:
            raise DomainError("Forbidden", 403)
        booked = conn.execute("SELECT 1 FROM bookings WHERE slot_id = ?", (slot_id,)).fetchone()
        if booked:
            raise DomainError("Booked slots cannot be deleted", 409)
        conn.execute("DELETE FROM interview_slots WHERE id = ?", (slot_id,))


def owned_job(conn, employer_id: int, job_id: int):
    if not is_valid_db_id(job_id):
        raise NotFoundError("Job not found")
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise NotFoundError("Job not found")
    if job["employer_id"] != employer_id:
        raise DomainError("Forbidden", 403)
    return job


def delete_job(conn, employer_id: int, job_id: int) -> None:
    if not is_valid_db_id(job_id):
        raise NotFoundError("Job not found")
    with transaction(conn, immediate=True):
        owned_job(conn, employer_id, job_id)

        has_app = conn.execute("SELECT 1 FROM applications WHERE job_id = ? LIMIT 1", (job_id,)).fetchone()
        has_slot = conn.execute("SELECT 1 FROM interview_slots WHERE job_id = ? LIMIT 1", (job_id,)).fetchone()
        if has_app or has_slot:
            raise DomainError("Job has applications or interview slots", 409)

        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))


def update_application_status(conn, employer_id: int, application_id: int, status: str) -> int:
    if not is_valid_db_id(application_id):
        raise NotFoundError("Application not found")
    with transaction(conn, immediate=True):
        row = conn.execute(
            """
            SELECT a.id, a.job_id, j.employer_id
            FROM applications AS a
            JOIN jobs AS j ON j.id = a.job_id
            WHERE a.id = ?
            """,
            (application_id,),
        ).fetchone()
        if row is None:
            raise NotFoundError("Application not found")
        if row["employer_id"] != employer_id:
            raise DomainError("Forbidden", 403)
        if status not in VALID_STATUSES:
            raise DomainError("Invalid application status", 400)
        conn.execute("UPDATE applications SET status = ? WHERE id = ?", (status, application_id))
        return int(row["job_id"])


def book_slot(conn, candidate_id: int, application_id: int, slot_id: int, *, now=None) -> int:
    if not is_valid_db_id(application_id):
        raise NotFoundError("Application not found")
    try:
        with transaction(conn, immediate=True):
            current_now = (now or utc_now()).astimezone(timezone.utc)
            application = conn.execute(
                """
                SELECT a.id, a.candidate_id, a.job_id, a.status, j.employer_id
                FROM applications AS a
                JOIN jobs AS j ON j.id = a.job_id
                WHERE a.id = ?
                """,
                (application_id,),
            ).fetchone()
            if application is None:
                raise NotFoundError("Application not found")
            if application["candidate_id"] != candidate_id:
                raise DomainError("Forbidden", 403)
            if application["status"] != "Interviewing":
                raise DomainError("Application must be Interviewing", 409)

            existing_application = conn.execute(
                "SELECT 1 FROM bookings WHERE application_id = ?",
                (application_id,),
            ).fetchone()
            if existing_application:
                raise DomainError("Application already has interview booking", 409)

            if not is_valid_db_id(slot_id):
                raise NotFoundError("Interview slot not found")
            slot = conn.execute(
                """
                SELECT id, job_id, employer_id, start_at, end_at
                FROM interview_slots
                WHERE id = ?
                """,
                (slot_id,),
            ).fetchone()
            if slot is None:
                raise NotFoundError("Interview slot not found")
            if slot["employer_id"] != application["employer_id"]:
                raise DomainError("Slot does not belong to this application", 403)
            if datetime.fromisoformat(slot["start_at"]).astimezone(timezone.utc) <= current_now:
                raise DomainError("Interview slot is no longer in the future", 409)

            existing_slot = conn.execute(
                "SELECT 1 FROM bookings WHERE slot_id = ?",
                (slot_id,),
            ).fetchone()
            if existing_slot:
                raise DomainError("Slot already booked", 409)

            overlap = conn.execute(
                """
                SELECT 1 FROM bookings AS b
                JOIN applications AS a ON a.id = b.application_id
                JOIN interview_slots AS s ON s.id = b.slot_id
                WHERE a.candidate_id = ?
                  AND replace(s.start_at, 'Z', '+00:00') < ?
                  AND replace(s.end_at, 'Z', '+00:00') > ?
                LIMIT 1
                """,
                (candidate_id, slot["end_at"].replace("Z", "+00:00"), slot["start_at"].replace("Z", "+00:00")),
            ).fetchone()
            if overlap:
                raise DomainError("Candidate already has an overlapping interview booking", 409)

            cursor = conn.execute(
                "INSERT INTO bookings(application_id, slot_id, booked_at) VALUES (?, ?, ?)",
                (application_id, slot_id, iso_utc(current_now)),
            )
            return int(cursor.lastrowid)
    except sqlite3.IntegrityError as exc:
        if "application_id" in str(exc):
            raise DomainError("Application already has interview booking", 409) from exc
        raise DomainError("Slot already booked", 409) from exc


_SQLITE_SAFE_LIKE_BYTES = 45000
_ASCII_LOWER_TABLE = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _ascii_lower(value: str) -> str:
    return value.translate(_ASCII_LOWER_TABLE)


def search_jobs(conn, query: str):
    escaped = _escape_like(query)
    pattern = f"%{escaped}%"
    if "\x00" not in query and len(pattern.encode("utf-8")) <= _SQLITE_SAFE_LIKE_BYTES:
        return conn.execute(
            """
            SELECT j.id, j.title, j.description, j.required_skills_json, c.company_name
            FROM jobs AS j
            JOIN company_profiles AS c ON c.user_id = j.employer_id
            WHERE j.title LIKE ? ESCAPE '\\' COLLATE NOCASE
               OR j.description LIKE ? ESCAPE '\\' COLLATE NOCASE
               OR c.company_name LIKE ? ESCAPE '\\' COLLATE NOCASE
            ORDER BY j.title COLLATE NOCASE, j.id
            """,
            (pattern, pattern, pattern),
        ).fetchall()

    needle = _ascii_lower(query)
    rows = conn.execute(
        """
        SELECT j.id, j.title, j.description, j.required_skills_json, c.company_name
        FROM jobs AS j
        JOIN company_profiles AS c ON c.user_id = j.employer_id
        ORDER BY j.title COLLATE NOCASE, j.id
        """
    ).fetchall()
    return [
        row
        for row in rows
        if needle in _ascii_lower(row["title"])
        or needle in _ascii_lower(row["description"])
        or needle in _ascii_lower(row["company_name"])
    ]
