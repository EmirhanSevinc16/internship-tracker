"""
SQLite database manager for central internship tracking (`internship_tracker.db`).
Handles schema initialization (WAL + foreign keys), blacklist checks,
cross-platform upsert/merge via deduplicator, status transitions, and audit logs.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from core.deduplicator import find_matching_job, merge_job_fields
from core.normalizer import (
    clean_whitespace,
    make_dedup_key,
    normalize_company,
    normalize_title,
    standardize_date,
    standardize_employment_type,
    standardize_work_model,
)

VALID_STATUSES = {
    "UNSCORED",
    "PENDING_DETAIL",
    "NEW",
    "SAVED",
    "APPLIED",
    "INTERVIEW",
    "OFFER",
    "REJECTED",
    "BLACKLISTED",
    "EXPIRED",
}


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class DBManager:
    """Manages SQLite connections, schema lifecycle, and job persistence."""

    def __init__(self, db_path: str | Path = "data/internship_tracker.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def get_connection(self) -> Iterator[sqlite3.Connection]:
        """Open a SQLite connection with WAL mode and foreign keys, committing and closing on exit."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        """Create tables and indexes if they do not exist."""
        with self.get_connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_key TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL,
                    norm_company TEXT NOT NULL,
                    norm_title TEXT NOT NULL,
                    location TEXT DEFAULT '',
                    work_model TEXT DEFAULT 'Unknown',
                    employment_type TEXT DEFAULT 'Unknown',
                    description TEXT NULL,
                    short_description TEXT NULL,
                    posted_at TEXT NULL,
                    deadline TEXT NULL,
                    platforms_json TEXT NOT NULL,
                    urls_json TEXT NOT NULL,
                    raw_metadata_json TEXT NOT NULL DEFAULT '{}',
                    match_score REAL NULL,
                    match_reason TEXT NULL,
                    top_positive TEXT NULL,
                    top_negative TEXT NULL,
                    rejection_reason TEXT NULL,
                    status TEXT NOT NULL DEFAULT 'UNSCORED',
                    applied_at TEXT NULL,
                    application_outcome TEXT NOT NULL DEFAULT 'ONGOING',
                    stage_history TEXT NOT NULL DEFAULT '[]',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
                CREATE INDEX IF NOT EXISTS idx_jobs_norm_company ON jobs(norm_company);
                CREATE INDEX IF NOT EXISTS idx_jobs_last_seen ON jobs(last_seen_at);

                CREATE TABLE IF NOT EXISTS company_blacklist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    norm_company TEXT UNIQUE NOT NULL,
                    display_name TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS application_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    old_status TEXT NULL,
                    new_status TEXT NOT NULL,
                    note TEXT NULL,
                    changed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scrape_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NULL,
                    raw_count INTEGER DEFAULT 0,
                    inserted_count INTEGER DEFAULT 0,
                    merged_count INTEGER DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'RUNNING'
                );
                """
            )
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            for col_name, col_def in (
                ("top_positive", "TEXT NULL"),
                ("top_negative", "TEXT NULL"),
                ("applied_at", "TEXT NULL"),
                ("application_outcome", "TEXT NOT NULL DEFAULT 'ONGOING'"),
                ("stage_history", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}")

            conn.execute(
                "UPDATE jobs SET application_outcome = 'ONGOING' WHERE application_outcome IS NULL OR TRIM(application_outcome) = ''"
            )
            conn.execute(
                "UPDATE jobs SET stage_history = '[]' WHERE stage_history IS NULL OR TRIM(stage_history) = ''"
            )

    def add_to_blacklist(self, company_name: str, reason: str = "") -> None:
        """Add a company to company_blacklist using its normalized name."""
        norm = normalize_company(company_name)
        if not norm:
            raise ValueError("Gecerli bir sirket adi girilmelidir.")
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO company_blacklist (norm_company, display_name, reason, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(norm_company) DO UPDATE SET
                    display_name = excluded.display_name,
                    reason = excluded.reason
                """,
                (norm, clean_whitespace(company_name), reason, utc_now_iso()),
            )

    def is_blacklisted(self, norm_company: str) -> bool:
        """Return True if normalized company name is in company_blacklist."""
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM company_blacklist WHERE norm_company = ?",
                (norm_company,),
            ).fetchone()
            return row is not None

    def _prepare_canonical_job(self, raw_job: dict[str, Any]) -> dict[str, Any]:
        """Normalize incoming scraper dict into canonical fields."""
        title = clean_whitespace(raw_job.get("title", ""))
        company = clean_whitespace(raw_job.get("company", ""))
        norm_comp = normalize_company(company)
        norm_tit = normalize_title(title)
        dedup_key = make_dedup_key(norm_comp, norm_tit)

        location = clean_whitespace(raw_job.get("location", ""))
        work_model = standardize_work_model(
            raw_job.get("work_model"),
            raw_location=location,
            is_remote=raw_job.get("is_remote"),
        )
        employment_type = standardize_employment_type(raw_job.get("employment_type"))

        description = raw_job.get("description")
        if description is not None:
            description = str(description).strip() or None

        short_desc = raw_job.get("short_description") or raw_job.get("short_desc")
        if short_desc is not None:
            short_desc = clean_whitespace(str(short_desc)) or None

        return {
            "dedup_key": dedup_key,
            "title": title,
            "company": company,
            "norm_company": norm_comp,
            "norm_title": norm_tit,
            "location": location,
            "work_model": work_model,
            "employment_type": employment_type,
            "description": description,
            "short_description": short_desc,
            "posted_at": standardize_date(raw_job.get("posted_at") or raw_job.get("date_posted")),
            "deadline": standardize_date(raw_job.get("deadline")),
            "platform": clean_whitespace(raw_job.get("platform", "")),
            "url": (raw_job.get("url") or raw_job.get("job_url") or "").strip(),
            "raw_metadata": raw_job.get("raw_metadata") or {},
        }

    def upsert_job(self, raw_job: dict[str, Any]) -> tuple[int, str]:
        """
        Insert a new job or merge into an existing cross-platform match.
        Returns (job_id, action) where action is 'inserted' or 'merged'.
        """
        job = self._prepare_canonical_job(raw_job)
        now_iso = utc_now_iso()

        with self.get_connection() as conn:
            existing = find_matching_job(
                conn=conn,
                url=job["url"],
                dedup_key=job["dedup_key"],
                norm_company=job["norm_company"],
                norm_title=job["norm_title"],
            )

            if existing is not None:
                merged = merge_job_fields(existing, job, now_iso)
                new_status = existing["status"]
                if new_status == "PENDING_DETAIL" and merged["description"]:
                    new_status = "UNSCORED"
                conn.execute(
                    """
                    UPDATE jobs SET
                        location = ?,
                        work_model = ?,
                        employment_type = ?,
                        description = ?,
                        short_description = ?,
                        posted_at = ?,
                        deadline = ?,
                        platforms_json = ?,
                        urls_json = ?,
                        raw_metadata_json = ?,
                        status = ?,
                        last_seen_at = ?
                    WHERE id = ?
                    """,
                    (
                        merged["location"],
                        merged["work_model"],
                        merged["employment_type"],
                        merged["description"],
                        merged["short_description"],
                        merged["posted_at"],
                        merged["deadline"],
                        merged["platforms_json"],
                        merged["urls_json"],
                        merged["raw_metadata_json"],
                        new_status,
                        merged["last_seen_at"],
                        existing["id"],
                    ),
                )
                return int(existing["id"]), "merged"

            blacklisted = conn.execute(
                "SELECT 1 FROM company_blacklist WHERE norm_company = ?",
                (job["norm_company"],),
            ).fetchone()
            initial_status = "BLACKLISTED" if blacklisted else "UNSCORED"

            platforms = [job["platform"]] if job["platform"] else []
            urls = {job["platform"]: job["url"]} if (job["platform"] and job["url"]) else {}

            cursor = conn.execute(
                """
                INSERT INTO jobs (
                    dedup_key, title, company, norm_company, norm_title,
                    location, work_model, employment_type,
                    description, short_description, posted_at, deadline,
                    platforms_json, urls_json, raw_metadata_json,
                    status, first_seen_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["dedup_key"],
                    job["title"],
                    job["company"],
                    job["norm_company"],
                    job["norm_title"],
                    job["location"],
                    job["work_model"],
                    job["employment_type"],
                    job["description"],
                    job["short_description"],
                    job["posted_at"],
                    job["deadline"],
                    json.dumps(platforms, ensure_ascii=False),
                    json.dumps(urls, ensure_ascii=False),
                    json.dumps(job["raw_metadata"], ensure_ascii=False),
                    initial_status,
                    now_iso,
                    now_iso,
                ),
            )
            return int(cursor.lastrowid), "inserted"

    def update_job_status(
        self,
        job_id: int,
        new_status: str,
        rejection_reason: str | None = None,
        note: str | None = None,
    ) -> None:
        """Update job status, optionally record rejection_reason, and append to application_logs."""
        if new_status not in VALID_STATUSES:
            raise ValueError(f"Gecersiz status: {new_status}")

        with self.get_connection() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise LookupError(f"Ilan bulunamadi: id={job_id}")

            old_status = row["status"]
            if rejection_reason is not None:
                conn.execute(
                    "UPDATE jobs SET status = ?, rejection_reason = ? WHERE id = ?",
                    (new_status, rejection_reason, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET status = ? WHERE id = ?",
                    (new_status, job_id),
                )

            conn.execute(
                """
                INSERT INTO application_logs (job_id, old_status, new_status, note, changed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (job_id, old_status, new_status, note or rejection_reason, utc_now_iso()),
            )

    def update_score(
        self,
        job_id: int,
        score: float,
        top_positive: str,
        top_negative: str,
        reason: str,
    ) -> None:
        """
        Persist match_score, top_positive, top_negative, and match_reason.
        Transitions UNSCORED jobs to NEW (blacklisted jobs remain BLACKLISTED).
        """
        with self.get_connection() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise LookupError(f"Ilan bulunamadi: id={job_id}")

            old_status = row["status"]
            new_status = "NEW" if old_status in ("UNSCORED", "PENDING_DETAIL") else old_status

            conn.execute(
                """
                UPDATE jobs
                SET match_score = ?, top_positive = ?, top_negative = ?, match_reason = ?, status = ?
                WHERE id = ?
                """,
                (score, top_positive, top_negative, reason, new_status, job_id),
            )

            if new_status != old_status:
                conn.execute(
                    """
                    INSERT INTO application_logs (job_id, old_status, new_status, note, changed_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (job_id, old_status, new_status, f"Agent2 Skorladi: {score}", utc_now_iso()),
                )

    def update_job_score(
        self,
        job_id: int,
        score: float,
        reason: str | None = None,
    ) -> None:
        """
        Persist match_score and match_reason.
        Transitions UNSCORED jobs to NEW (all scored non-blacklisted jobs remain visible).
        """
        with self.get_connection() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise LookupError(f"Ilan bulunamadi: id={job_id}")

            old_status = row["status"]
            new_status = "NEW" if old_status in ("UNSCORED", "PENDING_DETAIL") else old_status

            conn.execute(
                """
                UPDATE jobs
                SET match_score = ?, match_reason = ?, status = ?
                WHERE id = ?
                """,
                (score, reason, new_status, job_id),
            )

            if new_status != old_status:
                conn.execute(
                    """
                    INSERT INTO application_logs (job_id, old_status, new_status, note, changed_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (job_id, old_status, new_status, f"Skorlandi: {score}", utc_now_iso()),
                )

    def get_job_by_id(self, job_id: int) -> dict[str, Any] | None:
        """Fetch a single job row as a dict."""
        with self.get_connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(row) if row is not None else None

    def list_jobs(self, status: str | None = None) -> list[dict[str, Any]]:
        """List jobs optionally filtered by status, ordered by match_score DESC."""
        with self.get_connection() as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = ?
                    ORDER BY match_score DESC NULLS LAST, last_seen_at DESC
                    """,
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM jobs
                    ORDER BY match_score DESC NULLS LAST, last_seen_at DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def get_jobs_filtered(
        self,
        status: str = "NEW",
        min_score: int = 45,
        source: str = "Tümü",
        search_query: str = "",
        outcomes: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Query jobs for the UI with status, score, platform source, outcome, and search filters."""
        clauses: list[str] = []
        params: list[Any] = []

        if status == "REJECTED":
            clauses.append("(status IN ('REJECTED', 'BLACKLISTED') OR (status = 'NEW' AND COALESCE(match_score, 0) = 0))")
        elif status and status != "ALL":
            clauses.append("status = ?")
            params.append(status)

        if status == "APPLIED" and outcomes is not None:
            if not outcomes:
                return []
            placeholders = ", ".join("?" for _ in outcomes)
            clauses.append(f"COALESCE(application_outcome, 'ONGOING') IN ({placeholders})")
            params.extend(outcomes)

        if min_score > 0:
            clauses.append("COALESCE(match_score, 0) >= ?")
            params.append(min_score)

        if source and source != "Tümü":
            clauses.append("platforms_json LIKE ?")
            params.append(f"%{source}%")

        q = (search_query or "").strip()
        if q:
            like_q = f"%{q}%"
            clauses.append(
                "(title LIKE ? OR company LIKE ? OR location LIKE ? OR COALESCE(description, '') LIKE ?)"
            )
            params.extend([like_q, like_q, like_q, like_q])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT * FROM jobs
            {where_sql}
            ORDER BY match_score DESC NULLS LAST, last_seen_at DESC, id ASC
        """
        with self.get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def mark_as_applied(self, job_id: int) -> None:
        """Mark a job as APPLIED, set applied_at timestamp, and log the transition."""
        now_iso = utc_now_iso()
        with self.get_connection() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise LookupError(f"Ilan bulunamadi: id={job_id}")
            old_status = row["status"]
            conn.execute(
                "UPDATE jobs SET status = 'APPLIED', applied_at = ? WHERE id = ?",
                (now_iso, job_id),
            )
            conn.execute(
                """
                INSERT INTO application_logs (job_id, old_status, new_status, note, changed_at)
                VALUES (?, ?, 'APPLIED', 'UI uzerinden basvuruldu olarak isaretlendi', ?)
                """,
                (job_id, old_status, now_iso),
            )

    def mark_as_rejected(self, job_id: int, reason: str) -> None:
        """Mark a job as REJECTED with rejection_reason and log the transition."""
        clean_reason = clean_whitespace(reason) or "Belirtilmedi"
        self.update_job_status(
            job_id=job_id,
            new_status="REJECTED",
            rejection_reason=clean_reason,
            note=clean_reason,
        )

    def toggle_company_rejected(self, job_id: int) -> str:
        """
        Toggle application_outcome between 'ONGOING' and 'COMPANY_REJECTED' for an applied job.
        Returns the new application_outcome value.
        """
        now_iso = utc_now_iso()
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT status, COALESCE(application_outcome, 'ONGOING') AS outcome FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise LookupError(f"Ilan bulunamadi: id={job_id}")

            new_outcome = "ONGOING" if row["outcome"] == "COMPANY_REJECTED" else "COMPANY_REJECTED"
            conn.execute(
                "UPDATE jobs SET application_outcome = ? WHERE id = ?",
                (new_outcome, job_id),
            )
            conn.execute(
                """
                INSERT INTO application_logs (job_id, old_status, new_status, note, changed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    row["status"],
                    row["status"],
                    f"Basvuru sonucu guncellendi: {new_outcome}",
                    now_iso,
                ),
            )
            return new_outcome

    def add_stage_note(
        self,
        job_id: int,
        note: str,
        date_str: str | None = None,
    ) -> list[dict[str, str]]:
        """
        Append a chronological stage progress entry to jobs.stage_history JSON list.
        Returns the updated stage_history list.
        """
        clean_note = clean_whitespace(note)
        if not clean_note:
            raise ValueError("Asama notu bos olamaz.")

        entry_date = date_str or datetime.now().strftime("%Y-%m-%d")
        now_iso = utc_now_iso()

        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT status, stage_history FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise LookupError(f"Ilan bulunamadi: id={job_id}")

            try:
                history = json.loads(row["stage_history"] or "[]")
                if not isinstance(history, list):
                    history = []
            except Exception:
                history = []

            history.append({"date": entry_date, "note": clean_note})
            conn.execute(
                "UPDATE jobs SET stage_history = ? WHERE id = ?",
                (json.dumps(history, ensure_ascii=False), job_id),
            )
            conn.execute(
                """
                INSERT INTO application_logs (job_id, old_status, new_status, note, changed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (job_id, row["status"], row["status"], f"Asama eklendi ({entry_date}): {clean_note}", now_iso),
            )
            return history

    def get_existing_dedup_keys(self) -> set[str]:
        """Return all dedup_key values currently stored in jobs."""
        with self.get_connection() as conn:
            rows = conn.execute("SELECT dedup_key FROM jobs").fetchall()
            return {row["dedup_key"] for row in rows if row["dedup_key"]}

    def get_existing_urls(self) -> set[str]:
        """Return all known job URLs currently stored in jobs.urls_json."""
        urls: set[str] = set()
        with self.get_connection() as conn:
            rows = conn.execute("SELECT urls_json FROM jobs").fetchall()
            for row in rows:
                try:
                    mapping = json.loads(row["urls_json"] or "{}")
                    if isinstance(mapping, dict):
                        for u in mapping.values():
                            if u:
                                urls.add(str(u).strip())
                except Exception:
                    continue
        return urls

    def get_dashboard_metrics(self) -> dict[str, int]:
        """Return summary counts for the decision-support dashboard."""
        with self.get_connection() as conn:
            row = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'NEW' THEN 1 ELSE 0 END) AS new_count,
                    SUM(CASE WHEN status = 'NEW' AND COALESCE(match_score, 0) >= 70 THEN 1 ELSE 0 END) AS high_match_count,
                    SUM(CASE WHEN status = 'APPLIED' THEN 1 ELSE 0 END) AS applied_count,
                    SUM(CASE WHEN status = 'REJECTED' THEN 1 ELSE 0 END) AS unapplied_count,
                    SUM(CASE WHEN status = 'APPLIED' AND COALESCE(application_outcome, 'ONGOING') = 'COMPANY_REJECTED' THEN 1 ELSE 0 END) AS company_rejected_count,
                    SUM(CASE WHEN status = 'PENDING_DETAIL' THEN 1 ELSE 0 END) AS pending_detail_count
                FROM jobs
                """
            ).fetchone()
            unapplied = int(row["unapplied_count"] or 0)
            company_rejected = int(row["company_rejected_count"] or 0)
            return {
                "new_count": int(row["new_count"] or 0),
                "high_match_count": int(row["high_match_count"] or 0),
                "applied_count": int(row["applied_count"] or 0),
                "unapplied_count": unapplied,
                "company_rejected_count": company_rejected,
                "pending_detail_count": int(row["pending_detail_count"] or 0),
                "rejected_count": unapplied,
            }
