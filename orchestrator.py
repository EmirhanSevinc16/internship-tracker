"""
Central Orchestrator (`orchestrator.py`).
Runs LinkedIn, Kariyer.net, and Youthall scrapers sequentially in isolated
try-except blocks, logs each run to `scrape_runs`, and upserts/deduplicates
all discovered jobs into `data/internship_tracker.db`.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable

from agents.scorer_agent import run_scorer
from core.db_manager import DBManager, utc_now_iso
from scrapers.kariyernet.kariyernet_taslak import fetch_jobs as fetch_kariyernet
from scrapers.linkedin.linkedin_taslak import fetch_jobs as fetch_linkedin
from scrapers.youthall.youthall_taslak import fetch_jobs as fetch_youthall
from sync.drive_sync import pull_db, push_db

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DB_PATH = "data/internship_tracker.db"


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

    try:
        jobs = fetcher()
        raw_count = len(jobs)
        for job in jobs:
            _, action = db.upsert_job(job)
            if action == "inserted":
                inserted_count += 1
            else:
                merged_count += 1
        status = "SUCCESS"
    except Exception as exc:
        print(f"[HATA] {platform} scraper basarisiz oldu: {type(exc).__name__}: {exc}")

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
        "raw_count": raw_count,
        "inserted_count": inserted_count,
        "merged_count": merged_count,
    }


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


def main() -> None:
    args = parse_args()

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

    pipelines: list[tuple[str, Callable[[], list[dict[str, Any]]]]] = [
        (
            "LinkedIn",
            lambda: fetch_linkedin(
                backfill=args.backfill,
                existing_dedup_keys=existing_dedup_keys,
                existing_urls=existing_urls,
            ),
        ),
        (
            "Kariyer.net",
            lambda: fetch_kariyernet(
                backfill=args.backfill,
                existing_dedup_keys=existing_dedup_keys,
                existing_urls=existing_urls,
            ),
        ),
        ("Youthall", fetch_youthall),
    ]

    print("[ORCHESTRATOR] Adim 2/4: Scraper'lar calistiriliyor (Process)...")
    summaries = [run_platform(db, name, fn) for name, fn in pipelines]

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
        print(
            f"  - {s['platform']:12s} | Durum: {s['status']:7s} | "
            f"Ham: {s['raw_count']:3d} | Yeni (inserted): {s['inserted_count']:3d} | "
            f"Birlesen (merged): {s['merged_count']:3d}"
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


if __name__ == "__main__":
    main()
