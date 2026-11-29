"""
Cross-platform job deduplication and field-enrichment engine.
Implements 3-tier matching:
  1. Exact URL match in urls_json
  2. Canonical SHA-256 dedup_key match
  3. Fuzzy match via rapidfuzz (company similarity >= 85 and title token_sort_ratio >= 88)
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from rapidfuzz import fuzz

COMPANY_FUZZY_THRESHOLD = 85
TITLE_FUZZY_THRESHOLD = 88


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default


def find_matching_job(
    conn: sqlite3.Connection,
    url: str,
    dedup_key: str,
    norm_company: str,
    norm_title: str,
) -> sqlite3.Row | None:
    """Locate an existing job row using 3-tier matching."""
    # Tier 1: Exact URL match
    if url:
        candidates = conn.execute(
            "SELECT * FROM jobs WHERE urls_json LIKE ?",
            (f"%{url}%",),
        ).fetchall()
        for row in candidates:
            urls_dict = _safe_json_loads(row["urls_json"], {})
            if url in urls_dict.values():
                return row

    # Tier 2: Canonical dedup_key hash match
    if dedup_key:
        row = conn.execute(
            "SELECT * FROM jobs WHERE dedup_key = ?",
            (dedup_key,),
        ).fetchone()
        if row is not None:
            return row

    # Tier 3: Fuzzy match under same or similar company
    if norm_company and norm_title:
        rows = conn.execute("SELECT * FROM jobs").fetchall()
        best_row: sqlite3.Row | None = None
        best_score = 0.0

        for row in rows:
            existing_company = row["norm_company"] or ""
            if existing_company != norm_company:
                if fuzz.token_sort_ratio(norm_company, existing_company) < COMPANY_FUZZY_THRESHOLD:
                    continue

            title_score = fuzz.token_sort_ratio(norm_title, row["norm_title"] or "")
            if title_score >= TITLE_FUZZY_THRESHOLD and title_score > best_score:
                best_score = title_score
                best_row = row

        if best_row is not None:
            return best_row

    return None


def merge_job_fields(
    existing: sqlite3.Row,
    incoming: dict[str, Any],
    now_iso: str,
) -> dict[str, Any]:
    """
    Build updated column values by merging incoming job data into an existing row.
    Enriches missing fields without overwriting user-managed decisions
    (status, match_score, match_reason, rejection_reason).
    """
    platforms: list[str] = _safe_json_loads(existing["platforms_json"], [])
    in_platform = incoming.get("platform", "")
    if in_platform and in_platform not in platforms:
        platforms.append(in_platform)

    urls: dict[str, str] = _safe_json_loads(existing["urls_json"], {})
    in_url = incoming.get("url", "")
    if in_platform and in_url:
        urls[in_platform] = in_url

    metadata: dict[str, Any] = _safe_json_loads(existing["raw_metadata_json"], {})
    in_meta = incoming.get("raw_metadata") or {}
    if isinstance(in_meta, dict):
        for k, v in in_meta.items():
            if k not in metadata and v is not None:
                metadata[k] = v

    def pick_if_empty(existing_val: str | None, incoming_val: str | None, empty_sentinels: tuple[str, ...] = ("", "Unknown")) -> str | None:
        if existing_val and existing_val not in empty_sentinels:
            return existing_val
        if incoming_val and incoming_val not in empty_sentinels:
            return incoming_val
        return existing_val

    return {
        "location": pick_if_empty(existing["location"], incoming.get("location"), ("",)),
        "work_model": pick_if_empty(existing["work_model"], incoming.get("work_model")),
        "employment_type": pick_if_empty(existing["employment_type"], incoming.get("employment_type")),
        "description": pick_if_empty(existing["description"], incoming.get("description"), ("",)),
        "short_description": pick_if_empty(existing["short_description"], incoming.get("short_description"), ("",)),
        "posted_at": pick_if_empty(existing["posted_at"], incoming.get("posted_at"), ("",)),
        "deadline": pick_if_empty(existing["deadline"], incoming.get("deadline"), ("",)),
        "platforms_json": json.dumps(platforms, ensure_ascii=False),
        "urls_json": json.dumps(urls, ensure_ascii=False),
        "raw_metadata_json": json.dumps(metadata, ensure_ascii=False),
        "last_seen_at": now_iso,
    }
