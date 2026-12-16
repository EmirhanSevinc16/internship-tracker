"""
Central Orchestrator (`orchestrator.py`).
Runs LinkedIn, Kariyer.net, and Youthall scrapers sequentially in isolated
try-except blocks, logs each run to `scrape_runs`, and upserts/deduplicates
all discovered jobs into `data/internship_tracker.db`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import requests

from agents.scorer_agent import run_scorer
from core.db_manager import DBManager, utc_now_iso
from scrapers.kariyernet import kariyernet_taslak as kariyernet_mod
from scrapers.linkedin import linkedin_taslak as linkedin_mod
from scrapers.youthall import youthall_taslak as youthall_mod
from sync.drive_sync import pull_db, push_db

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DB_PATH = "data/internship_tracker.db"
LOCK_FILE = Path("logs/orchestrator.lock")
LOCK_STALE_SECONDS = 7200  # 2 saat ustu eski/takili lock otomatik temizlenir


@contextmanager
def acquire_run_lock(
    lock_path: Path = LOCK_FILE,
    stale_seconds: int = LOCK_STALE_SECONDS,
) -> Iterator[None]:
    """Prevent concurrent orchestrator executions using a stale-aware lock file."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path.exists():
        age = time.time() - lock_path.stat().st_mtime
        if age < stale_seconds:
            raise RuntimeError(
                f"Baska bir orchestrator kosusu zaten aktif ({lock_path}, yas: {int(age)}s). Cikis yapiliyor."
            )
        print(f"[LOCK UYARI] Eski/takili lock dosyasi temizleniyor ({int(age)}s > {stale_seconds}s): {lock_path}")
        lock_path.unlink(missing_ok=True)

    lock_path.write_text(f"pid={os.getpid()}\nstarted_at={utc_now_iso()}\n", encoding="utf-8")
    try:
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def record_scrape_run(
    db: DBManager,
    platform: str,
    started_at: str,
    finished_at: str,
    raw_count: int,
    inserted_count: int,
    merged_count: int,
    status: str,
) -> None:
    """Persist execution metrics for a platform scrape run into scrape_runs."""
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO scrape_runs (
                platform, started_at, finished_at,
                raw_count, inserted_count, merged_count, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (platform, started_at, finished_at, raw_count, inserted_count, merged_count, status),
        )


def run_platform(
    db: DBManager,
    platform: str,
    fetcher: Callable[[], list[dict[str, Any]]],
    meta_ref: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one platform scraper safely and upsert results into SQLite."""
    print("\n" + "-" * 70)
    print(f"[ORCHESTRATOR] Baslatiliyor: {platform}")
    print("-" * 70)
    started_at = utc_now_iso()
    raw_count = 0
    inserted_count = 0
    merged_count = 0
    status = "FAILED"
    reason = ""

    if meta_ref is not None:
        meta_ref.update({"status": "SUCCESS", "http_status": None, "reason": ""})

    try:
        jobs = fetcher()
        raw_count = len(jobs)
        for job in jobs:
            _, action = db.upsert_job(job)
            if action == "inserted":
                inserted_count += 1
            else:
                merged_count += 1
        if meta_ref is not None:
            status = str(meta_ref.get("status") or "SUCCESS")
            reason = str(meta_ref.get("reason") or "")
        else:
            status = "SUCCESS"
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        print(f"[HATA] {platform} scraper basarisiz oldu: {reason}")

    finished_at = utc_now_iso()
    record_scrape_run(
        db=db,
        platform=platform,
        started_at=started_at,
        finished_at=finished_at,
        raw_count=raw_count,
        inserted_count=inserted_count,
        merged_count=merged_count,
        status=status,
    )

    return {
        "platform": platform,
        "status": status,
        "reason": reason,
        "raw_count": raw_count,
        "inserted_count": inserted_count,
        "merged_count": merged_count,
    }


def retry_pending_details(db: DBManager, max_per_run: int = 10) -> int:
    """Retry detail description fetching for PENDING_DETAIL jobs; promote enriched ones to UNSCORED."""
    pending_jobs = db.list_jobs(status="PENDING_DETAIL")[:max_per_run]
    if not pending_jobs:
        return 0

    print(f"\n[ORCHESTRATOR] {len(pending_jobs)} PENDING_DETAIL ilani icin detay yeniden deneniyor...")
    enriched = 0
    linkedin_blocked = False

    with requests.Session() as session:
        for job in pending_jobs:
            urls = json.loads(job.get("urls_json") or "{}")
            desc: str | None = None

            if "LinkedIn" in urls and not linkedin_blocked:
                desc, blocked = linkedin_mod.fetch_linkedin_detail_description(session, urls["LinkedIn"])
                if blocked:
                    linkedin_blocked = True
            if not desc and "Kariyer.net" in urls:
                session.headers.update(kariyernet_mod.HEADERS)
                desc = kariyernet_mod.fetch_detail_description(session, urls["Kariyer.net"])
            if not desc and "Youthall" in urls:
                session.headers.update(youthall_mod.HEADERS)
                desc = youthall_mod.fetch_detail_description(session, urls["Youthall"])

            if desc:
                with db.get_connection() as conn:
                    conn.execute(
                        "UPDATE jobs SET description = ?, status = 'UNSCORED' WHERE id = ?",
                        (desc, job["id"]),
                    )
                enriched += 1
                print(f"  -> #{job['id']} detay tamamlandi ({len(desc)} kr) -> UNSCORED")

    print(f"[ORCHESTRATOR] PENDING_DETAIL yeniden deneme sonucu: {enriched}/{len(pending_jobs)} tamamlandi.")
    return enriched


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Merkezi Staj Ilani Toplayici Orkestratoru")
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="Google Drive pull/push senkronizasyonunu atla (sadece lokalde calis).",
    )
    parser.add_argument(
        "--skip-score",
        action="store_true",
        help="Agent 2 AI puanlama asamasini atla.",
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Tek seferlik genis tarama modu (LinkedIn 30 gun + Kariyer.net tum sayfalar).",
    )
    return parser.parse_args()


def evaluate_exit_code(summaries: list[dict[str, Any]]) -> int:
    """Return non-zero exit code (1) if ALL platforms are BLOCKED or FAILED."""
    if summaries and all(s.get("status") in ("BLOCKED", "FAILED") for s in summaries):
        return 1
    return 0


def main() -> None:
    args = parse_args()

    try:
        with acquire_run_lock():
            _run_pipeline(args)
    except RuntimeError as exc:
        print(f"[ORCHESTRATOR LOCK] {exc}")
        sys.exit(2)


def _run_pipeline(args: argparse.Namespace) -> None:
    if not args.no_sync:
        print("[ORCHESTRATOR] Adim 1/4: Google Drive'dan veritabani cekiliyor (Pull)...")
        pull_db(DB_PATH)
    else:
        print("[ORCHESTRATOR] --no-sync aktif: Drive Pull atlandi.")

    db = DBManager(DB_PATH)
    existing_dedup_keys = db.get_existing_dedup_keys()
    existing_urls = db.get_existing_urls()
    print(
        f"[ORCHESTRATOR] Mod: {'BACKFILL (Mod 2)' if args.backfill else 'GUNLUK 48 SAAT (Mod 1)'} | "
        f"Mevcut DB kayitlari: {len(existing_dedup_keys)}"
    )

    pipelines: list[tuple[str, Callable[[], list[dict[str, Any]]], dict[str, Any]]] = [
        (
            "LinkedIn",
            lambda: linkedin_mod.fetch_jobs(
                backfill=args.backfill,
                existing_dedup_keys=existing_dedup_keys,
                existing_urls=existing_urls,
            ),
            linkedin_mod.LAST_RUN_META,
        ),
        (
            "Kariyer.net",
            lambda: kariyernet_mod.fetch_jobs(
                backfill=args.backfill,
                existing_dedup_keys=existing_dedup_keys,
                existing_urls=existing_urls,
            ),
            kariyernet_mod.LAST_RUN_META,
        ),
        ("Youthall", youthall_mod.fetch_jobs, youthall_mod.LAST_RUN_META),
    ]

    print("[ORCHESTRATOR] Adim 2/4: Scraper'lar calistiriliyor (Process)...")
    summaries = [run_platform(db, name, fn, meta) for name, fn, meta in pipelines]

    retry_pending_details(db)

    if not args.skip_score:
        print("\n[ORCHESTRATOR] Adim 3/4: Agent 2 ile yeni UNSCORED ilanlar puanlaniyor (Score)...")
        try:
            run_scorer(db_path=DB_PATH)
        except Exception as exc:
            print(f"[HATA] Agent 2 puanlama asamasinda hata: {type(exc).__name__}: {exc}")
    else:
        print("\n[ORCHESTRATOR] --skip-score aktif: Agent 2 puanlama atlandi.")

    all_jobs = db.list_jobs()

    print("\n" + "=" * 70)
    print("ORKESTRATOR OZET RAPORU (data/internship_tracker.db)")
    print("=" * 70)
    for s in summaries:
        reason_suffix = f" ({s['reason']})" if s.get("reason") else ""
        print(
            f"  - {s['platform']:12s} | Durum: {s['status']:7s} | "
            f"Ham: {s['raw_count']:3d} | Yeni (inserted): {s['inserted_count']:3d} | "
            f"Birlesen (merged): {s['merged_count']:3d}{reason_suffix}"
        )

    print(f"\nVeritabanindaki Toplam Benzersiz Ilan Sayisi: {len(all_jobs)}")

    if all_jobs:
        print("\nOrnek Kayitlar (Ilk 5):")
        for idx, row in enumerate(all_jobs[:5], start=1):
            platforms = json.loads(row["platforms_json"])
            desc_len = len(row["description"]) if row["description"] else 0
            short_len = len(row["short_description"]) if row["short_description"] else 0
            print(
                f"  [{idx}] #{row['id']} | {row['title']} | {row['company']} | "
                f"Konum: {row['location']} | Model: {row['work_model']} | "
                f"Status: {row['status']} | Platformlar: {platforms} | "
                f"Desc: {desc_len} kr / Short: {short_len} kr"
            )

    if not args.no_sync:
        print("\n[ORCHESTRATOR] Adim 4/4: Guncel veritabani Google Drive'a yukleniyor (Push)...")
        push_db(DB_PATH)
    else:
        print("\n[ORCHESTRATOR] --no-sync aktif: Drive Push atlandi.")

    exit_code = evaluate_exit_code(summaries)
    if exit_code != 0:
        print("\n" + "!" * 70)
        print("[KRITIK UYARI] TUM KAYNAKLAR BLOCKED/FAILED DURUMUNDA! Exit code: 1")
        print("!" * 70)
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
