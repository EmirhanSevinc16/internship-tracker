"""
PoC Script: LinkedIn Istanbul Internship Scraper using python-jobspy.
Fetches internship postings, analyzes data structure & description completeness,
deduplicates by job_url, and exports raw results to CSV and JSON.
"""

from __future__ import annotations

import random
import sys
import time
from pathlib import Path
from typing import Any

import pandas as pd
from jobspy import scrape_jobs

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

SEARCH_TERMS = [
    "Data Analyst Intern",
    "Veri Analizi Stajyeri",
    "Business Intelligence Intern",
    "Data Science Intern",
]

LOCATION = "Istanbul, Turkey"
HOURS_OLD = 72
RESULTS_WANTED = 15
SLEEP_SECONDS = 3

OUTPUT_DIR = Path("data")
CSV_PATH = OUTPUT_DIR / "sample_linkedin_jobs.csv"
JSON_PATH = OUTPUT_DIR / "sample_linkedin_jobs.json"


def is_non_empty_text(value: object) -> bool:
    """Return True if value is a non-null, non-whitespace string."""
    if pd.isna(value):
        return False
    return bool(str(value).strip())


def fetch_all_jobs() -> tuple[pd.DataFrame, dict[str, int]]:
    """Run scrape_jobs for each search term and return combined DataFrame + per-term counts."""
    frames: list[pd.DataFrame] = []
    term_counts: dict[str, int] = {}

    for idx, term in enumerate(SEARCH_TERMS):
        print(f"[{idx + 1}/{len(SEARCH_TERMS)}] Araniyor: '{term}' | Lokasyon: '{LOCATION}' ...")
        try:
            df_term = scrape_jobs(
                site_name=["linkedin"],
                search_term=term,
                location=LOCATION,
                hours_old=HOURS_OLD,
                results_wanted=RESULTS_WANTED,
                linkedin_fetch_description=True,
            )
            count = len(df_term) if df_term is not None else 0
            term_counts[term] = count
            print(f"  -> Bulunan ilan sayisi: {count}")
            if df_term is not None and not df_term.empty:
                frames.append(df_term)
        except Exception as exc:
            term_counts[term] = 0
            print(f"  -> HATA ('{term}'): {type(exc).__name__}: {exc}")

        if idx < len(SEARCH_TERMS) - 1:
            delay = random.uniform(4.5, 7.0)
            print(f"  -> Rate-limit onlemi: {delay:.2f} saniye bekleniyor...")
            time.sleep(delay)

    if not frames:
        return pd.DataFrame(), term_counts

    combined = pd.concat(frames, ignore_index=True)
    return combined, term_counts


def print_diagnostic_report(
    raw_df: pd.DataFrame,
    unique_df: pd.DataFrame,
    term_counts: dict[str, int],
) -> None:
    """Print data quality and diagnostic summary to terminal."""
    print("\n" + "=" * 70)
    print("VERI KALITESI & TANI RAPORU (PoC)")
    print("=" * 70)

    print("\n1. Arama Terimi Bazinda Ham Ilan Sayilari:")
    for term, count in term_counts.items():
        print(f"   - {term}: {count}")

    print(f"\n2. Toplam Ham Ilan Sayisi: {len(raw_df)}")
    print(f"   Tekillestirilmis (job_url) Benzersiz Ilan Sayisi: {len(unique_df)}")

    if unique_df.empty:
        print("\n[UYARI] Hic ilan cekilemedi. Rapor sonlandiriliyor.")
        return

    print(f"\n3. Donen DataFrame Kolonlari ({len(unique_df.columns)} adet):")
    print(f"   {list(unique_df.columns)}")

    if "description" in unique_df.columns:
        filled_mask = unique_df["description"].apply(is_non_empty_text)
        filled_count = int(filled_mask.sum())
        empty_count = int(len(unique_df) - filled_count)
        fill_rate = (filled_count / len(unique_df)) * 100
        print("\n4. 'description' (Is Tanimi) Doluluk Analizi:")
        print(f"   - Dolu : {filled_count} (%{fill_rate:.1f})")
        print(f"   - Bos  : {empty_count} (%{100 - fill_rate:.1f})")
    else:
        print("\n4. 'description' kolonu DataFrame icinde bulunamadi!")

    print("\n5. Ornek 3 Ilan Ozeti:")
    sample_df = unique_df.head(3)
    for i, (_, row) in enumerate(sample_df.iterrows(), start=1):
        title = row.get("title", "N/A")
        company = row.get("company", "N/A")
        location = row.get("location", "N/A")
        desc = row.get("description")
        desc_len = len(str(desc).strip()) if is_non_empty_text(desc) else 0
        print(f"   [{i}] Baslik   : {title}")
        print(f"       Sirket   : {company}")
        print(f"       Lokasyon : {location}")
        print(f"       Aciklama : {desc_len} karakter")


def save_outputs(df: pd.DataFrame) -> None:
    """Save deduplicated DataFrame to CSV and JSON."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")
    df.to_json(JSON_PATH, orient="records", force_ascii=False, indent=2, date_format="iso")
    print(f"\nDosyalar kaydedildi:")
    print(f"   - CSV : {CSV_PATH.resolve()}")
    print(f"   - JSON: {JSON_PATH.resolve()}")


def _clean_opt(value: object) -> Any:
    """Return None for NaN/None/empty values, otherwise the stripped value."""
    if value is None or pd.isna(value):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


def fetch_jobs() -> list[dict[str, Any]]:
    """Fetch LinkedIn jobs and return a list of canonical dicts for DBManager."""
    raw_df, _ = fetch_all_jobs()
    if raw_df.empty:
        return []

    if "job_url" in raw_df.columns:
        unique_df = raw_df.drop_duplicates(subset=["job_url"], keep="first").reset_index(drop=True)
    else:
        unique_df = raw_df.copy()

    extra_keys = (
        "id",
        "job_url_direct",
        "company_industry",
        "company_url",
        "emails",
        "skills",
        "job_function",
        "company_num_employees",
    )
    results: list[dict[str, Any]] = []
    for _, row in unique_df.iterrows():
        is_remote_val = _clean_opt(row.get("is_remote"))
        raw_meta = {
            k: str(v) if not isinstance(v, (str, int, float, bool)) else v
            for k in extra_keys
            if (v := _clean_opt(row.get(k))) is not None
        }
        date_val = _clean_opt(row.get("date_posted"))

        results.append(
            {
                "title": _clean_opt(row.get("title")) or "",
                "company": _clean_opt(row.get("company")) or "",
                "location": _clean_opt(row.get("location")) or "",
                "work_model": _clean_opt(row.get("work_from_home_type")) or "",
                "is_remote": bool(is_remote_val) if is_remote_val is not None else None,
                "employment_type": _clean_opt(row.get("job_type")) or _clean_opt(row.get("job_level")) or "",
                "description": _clean_opt(row.get("description")),
                "short_description": None,
                "posted_at": str(date_val) if date_val is not None else None,
                "deadline": None,
                "platform": "LinkedIn",
                "url": _clean_opt(row.get("job_url")) or "",
                "raw_metadata": raw_meta,
            }
        )
    return results


def main() -> None:
    raw_df, term_counts = fetch_all_jobs()

    if raw_df.empty:
        print_diagnostic_report(raw_df, raw_df, term_counts)
        return

    if "job_url" in raw_df.columns:
        unique_df = raw_df.drop_duplicates(subset=["job_url"], keep="first").reset_index(drop=True)
    else:
        unique_df = raw_df.copy()

    print_diagnostic_report(raw_df, unique_df, term_counts)
    save_outputs(unique_df)


if __name__ == "__main__":
    main()
