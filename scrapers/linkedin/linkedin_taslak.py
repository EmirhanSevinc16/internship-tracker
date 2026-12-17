"""
LinkedIn Istanbul Internship Scraper (`scrapers/linkedin/linkedin_taslak.py`).
Uses `python-jobspy` (`scrape_jobs`) to gather general Istanbul internship postings
via two broad queries ("Stajyer", "Intern") with `job_type="internship"`,
filters out non-internship leaks and negative keywords from `scrapers/anahtar_kelimeler.txt`,
skips known DB entries (`dedup_key` / `url`), and supports Mode 1 (Daily 48h) & Mode 2 (--backfill).
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any

import pandas as pd
import requests
from bs4 import BeautifulSoup
from jobspy import scrape_jobs

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.normalizer import make_dedup_key, normalize_company, normalize_title
from scrapers.kariyernet.kariyernet_taslak import (
    KEYWORDS_FILE,
    is_excluded_title,
    load_exclude_rules,
    tr_lower,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

SEARCH_TERMS = ["Stajyer OR Intern"]
LOCATION = "Istanbul, Turkey"

DAILY_HOURS_OLD = 48
DAILY_RESULTS_WANTED = 10

BACKFILL_HOURS_OLD = 720
BACKFILL_RESULTS_WANTED = 40

DELAY_MIN_SECONDS = 25.0
DELAY_MAX_SECONDS = 35.0

LAST_RUN_META: dict[str, Any] = {
    "status": "SUCCESS",
    "http_status": None,
    "reason": "",
}
LAST_DETAIL_BLOCKED: bool = False

AUTHWALL_URL_MARKERS = ("/authwall", "/login", "/uas/login", "session_redirect", "/checkpoint/")

DETAIL_DELAY_MIN_SECONDS = 4.0
DETAIL_DELAY_MAX_SECONDS = 7.0
MAX_DETAIL_FETCH = 10
DETAIL_REQUEST_TIMEOUT = 15

DETAIL_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.linkedin.com/jobs/",
}

DETAIL_SELECTORS = (
    ".show-more-less-html__markup",
    ".description__text",
    '[data-test-id="job-details"]',
)

OUTPUT_DIR = Path("data")
CSV_PATH = OUTPUT_DIR / "sample_linkedin_jobs.csv"
JSON_PATH = OUTPUT_DIR / "sample_linkedin_jobs.json"

INTERNSHIP_TITLE_SUBSTRINGS = (
    "staj",
    "stajyer",
    "intern",
    "internship",
    "genç yetenek",
    "part-time",
    "part time",
    "yarı zamanlı",
    "çalışma öğrencisi",
    "working student",
    "management trainee",
)
_MT_WORD_RE = re.compile(r"\bmt\b")


def is_non_empty_text(value: object) -> bool:
    """Return True if value is a non-null, non-whitespace string."""
    if pd.isna(value):
        return False
    return bool(str(value).strip())


def _clean_opt(value: object) -> Any:
    """Return None for NaN/None/empty values, otherwise the stripped value."""
    if value is None or pd.isna(value):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


def is_internship_job(title: str, job_type: str | None) -> bool:
    """
    Validate that a LinkedIn listing is genuinely an internship/student/trainee role.
    Accepts if `job_type` is 'internship' OR if `title` contains an internship indicator
    (checks both Turkish tr_lower and standard English lower so 'Intern' / 'Internship' match).
    """
    jt = (job_type or "").strip()
    if tr_lower(jt) == "internship" or jt.lower() == "internship":
        return True
    candidates = (tr_lower(title), (title or "").lower())
    for text in candidates:
        if any(tok in text for tok in INTERNSHIP_TITLE_SUBSTRINGS):
            return True
        if _MT_WORD_RE.search(text):
            return True
    return False


class _JobspyRateLimitHandler(logging.Handler):
    """Captures HTTP 429 / block messages logged by jobspy.linkedin without exceptions."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.rate_limited = False
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        msg = record.getMessage()
        lower = msg.lower()
        if "429" in lower or "blocked" in lower or "throttled" in lower:
            self.rate_limited = True
            self.messages.append(msg)


def fetch_all_jobs(backfill: bool = False) -> tuple[pd.DataFrame, dict[str, int]]:
    """Run scrape_jobs for each broad internship search term and return combined DataFrame + counts."""
    hours_old = BACKFILL_HOURS_OLD if backfill else DAILY_HOURS_OLD
    results_wanted = BACKFILL_RESULTS_WANTED if backfill else DAILY_RESULTS_WANTED
    mode_label = "MOD 2 (BACKFILL - 30 GUN)" if backfill else "MOD 1 (GUNLUK 48 SAAT)"
    print(f"[LINKEDIN] Calisma Modu: {mode_label} | hours_old={hours_old} | results_wanted={results_wanted}")

    proxy = os.getenv("LINKEDIN_PROXY", "").strip()
    scrape_kwargs: dict[str, Any] = {}
    if proxy:
        scrape_kwargs["proxies"] = [proxy]

    jobspy_logger = logging.getLogger("jobspy.linkedin")
    frames: list[pd.DataFrame] = []
    term_counts: dict[str, int] = {}
    any_rate_limited = False

    for idx, term in enumerate(SEARCH_TERMS):
        print(f"[{idx + 1}/{len(SEARCH_TERMS)}] Araniyor: '{term}' | Lokasyon: '{LOCATION}' ...")
        handler = _JobspyRateLimitHandler()
        jobspy_logger.addHandler(handler)
        try:
            df_term = scrape_jobs(
                site_name=["linkedin"],
                search_term=term,
                location=LOCATION,
                hours_old=hours_old,
                results_wanted=results_wanted,
                linkedin_fetch_description=False,
                **scrape_kwargs,
            )
            count = len(df_term) if df_term is not None else 0
            term_counts[term] = count
            print(f"  -> Bulunan ilan sayisi: {count}")
            if df_term is not None and not df_term.empty:
                frames.append(df_term)
        except Exception as exc:
            term_counts[term] = 0
            print(f"  -> HATA ('{term}'): {type(exc).__name__}: {exc}")
            if "429" in str(exc):
                handler.rate_limited = True
        finally:
            jobspy_logger.removeHandler(handler)

        if handler.rate_limited:
            any_rate_limited = True
            if idx < len(SEARCH_TERMS) - 1:
                print("[LINKEDIN UYARI] Rate limit (429) algilandi, IP sogumasi icin erken cikildi.")
                break

        if idx < len(SEARCH_TERMS) - 1:
            delay = random.uniform(DELAY_MIN_SECONDS, DELAY_MAX_SECONDS)
            print(f"  -> Rate-limit onlemi: {delay:.2f} saniye bekleniyor...")
            time.sleep(delay)

    if not frames:
        LAST_RUN_META.update(
            {
                "status": "BLOCKED" if any_rate_limited else "SUCCESS",
                "http_status": 429 if any_rate_limited else 200,
                "reason": "jobspy 429 rate-limit (0 sonuc)" if any_rate_limited else "",
            }
        )
        return pd.DataFrame(), term_counts

    combined = pd.concat(frames, ignore_index=True)
    LAST_RUN_META.update(
        {
            "status": "PARTIAL" if any_rate_limited else "SUCCESS",
            "http_status": 429 if any_rate_limited else 200,
            "reason": "jobspy kismi 429 rate-limit" if any_rate_limited else "",
        }
    )
    return combined, term_counts


def _clean_multiline(text: str) -> str:
    """Normalize whitespace per line and collapse excessive blank lines."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def parse_linkedin_detail_html(html: str) -> str | None:
    """Extract cleaned job description from LinkedIn guest job detail HTML."""
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    for selector in DETAIL_SELECTORS:
        el = soup.select_one(selector)
        if el:
            text = _clean_multiline(el.get_text(separator="\n", strip=True))
            if text:
                return text
    return None


def fetch_linkedin_detail_description(
    session: requests.Session,
    url: str,
) -> tuple[str | None, bool]:
    """
    Fetch full description for a single LinkedIn candidate URL.
    Returns (description_or_none, rate_limited_or_blocked).
    Treats HTTP 429, 403, 999, and authwall/login redirects as blocked and logs diagnostic details.
    """
    if not url:
        return None, False
    try:
        resp = session.get(url, headers=DETAIL_HEADERS, timeout=DETAIL_REQUEST_TIMEOUT)
        final_url = str(getattr(resp, "url", url) or url)
        body = resp.text or ""

        if resp.status_code in (429, 403, 999):
            print(
                f"  [LINKEDIN DETAY] Engellendi | HTTP {resp.status_code} | "
                f"URL: {final_url} | Boyut: {len(body)} kr"
            )
            return None, True

        if any(marker in final_url.lower() for marker in AUTHWALL_URL_MARKERS):
            print(
                f"  [LINKEDIN DETAY] Authwall/Login yonlendirmesi | HTTP {resp.status_code} | "
                f"Final URL: {final_url} | Boyut: {len(body)} kr"
            )
            return None, True

        if resp.status_code != 200:
            print(
                f"  [LINKEDIN DETAY] Beklenmeyen HTTP {resp.status_code} | "
                f"Final URL: {final_url} | Boyut: {len(body)} kr"
            )
            return None, False

        parsed = parse_linkedin_detail_html(body)
        if not parsed:
            print(
                f"  [LINKEDIN DETAY] Selector eslesmedi | HTTP 200 | "
                f"Final URL: {final_url} | Boyut: {len(body)} kr"
            )
        return parsed, False
    except Exception as exc:
        print(f"  [LINKEDIN DETAY] Istek hatasi: {type(exc).__name__}: {exc} | URL: {url}")
        return None, False


def enrich_candidates_with_details(
    candidates: list[dict[str, Any]],
    max_details: int = MAX_DETAIL_FETCH,
    session: requests.Session | None = None,
    sleep_fn: Any = time.sleep,
) -> int:
    """
    Stage 2: Fetch detail descriptions only for accepted new candidates (up to max_details).
    Stops gracefully on HTTP 429/403/999 or authwall without raising.
    Updates LAST_DETAIL_BLOCKED so callers (e.g. fetch_jobs) can mark LAST_RUN_META as PARTIAL.
    """
    global LAST_DETAIL_BLOCKED
    LAST_DETAIL_BLOCKED = False

    targets = [c for c in candidates if not c.get("description") and c.get("url")][:max_details]
    if not targets:
        return 0

    own_session = session is None
    sess = session or requests.Session()
    fetched = 0

    try:
        for idx, job in enumerate(targets):
            desc, blocked = fetch_linkedin_detail_description(sess, job["url"])
            if blocked:
                LAST_DETAIL_BLOCKED = True
                print(
                    "[LINKEDIN DETAY UYARI] HTTP 429/403/999 veya authwall algilandi, kalan adaylar icin detay cekimi durduruldu."
                )
                break
            if desc:
                job["description"] = desc
                fetched += 1
            if idx < len(targets) - 1:
                sleep_fn(random.uniform(DETAIL_DELAY_MIN_SECONDS, DETAIL_DELAY_MAX_SECONDS))
    finally:
        if own_session:
            sess.close()

    return fetched


def fetch_jobs(
    backfill: bool = False,
    existing_dedup_keys: set[str] | None = None,
    existing_urls: set[str] | None = None,
    fetch_details: bool = True,
) -> list[dict[str, Any]]:
    """
    Fetch LinkedIn Istanbul internship jobs in canonical dict format.
    Stage 1: Bulk search with linkedin_fetch_description=False.
    Stage 2: Detail description fetch ONLY for filtered, brand-new candidates (max 10).
    """
    exclude_rules = load_exclude_rules(KEYWORDS_FILE)
    raw_df, _ = fetch_all_jobs(backfill=backfill)

    if raw_df.empty:
        print(
            "[LINKEDIN OZET] Ham: 0 | Staj disi elenen: 0 | "
            "Negatif kelimeyle reddedilen: 0 | DB'de mevcut (atlanan): 0 | "
            "Yeni aday: 0 (Detay cekilen: 0)"
        )
        return []

    if "job_url" in raw_df.columns:
        unique_df = raw_df.drop_duplicates(subset=["job_url"], keep="first").reset_index(drop=True)
    else:
        unique_df = raw_df.copy()

    raw_count = len(unique_df)
    non_intern_count = 0
    excluded_count = 0
    skipped_existing = 0

    known_keys = existing_dedup_keys or set()
    known_urls = existing_urls or set()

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
        title = _clean_opt(row.get("title")) or ""
        company = _clean_opt(row.get("company")) or ""
        url = _clean_opt(row.get("job_url")) or ""
        job_type_val = _clean_opt(row.get("job_type")) or _clean_opt(row.get("job_level")) or ""

        if not is_internship_job(title, job_type_val):
            non_intern_count += 1
            continue

        if is_excluded_title(title, exclude_rules):
            excluded_count += 1
            continue

        d_key = make_dedup_key(normalize_company(company), normalize_title(title))
        if (d_key and d_key in known_keys) or (url and url in known_urls):
            skipped_existing += 1
            continue

        is_remote_val = _clean_opt(row.get("is_remote"))
        raw_meta = {
            k: str(v) if not isinstance(v, (str, int, float, bool)) else v
            for k in extra_keys
            if (v := _clean_opt(row.get(k))) is not None
        }
        date_val = _clean_opt(row.get("date_posted"))

        results.append(
            {
                "title": title,
                "company": company,
                "location": _clean_opt(row.get("location")) or "",
                "work_model": _clean_opt(row.get("work_from_home_type")) or "",
                "is_remote": bool(is_remote_val) if is_remote_val is not None else None,
                "employment_type": job_type_val or "internship",
                "description": _clean_opt(row.get("description")),
                "short_description": None,
                "posted_at": str(date_val) if date_val is not None else None,
                "deadline": None,
                "platform": "LinkedIn",
                "url": url,
                "raw_metadata": raw_meta,
            }
        )

    details_fetched = 0
    if fetch_details and results:
        details_fetched = enrich_candidates_with_details(results)
        if LAST_DETAIL_BLOCKED and LAST_RUN_META.get("status") == "SUCCESS":
            LAST_RUN_META.update(
                {
                    "status": "PARTIAL",
                    "reason": "Detay cekimi 429/403/999 veya authwall ile engellendi",
                }
            )

    print(
        f"[LINKEDIN OZET] Ham: {raw_count} | Staj disi elenen: {non_intern_count} | "
        f"Negatif kelimeyle reddedilen: {excluded_count} | DB'de mevcut (atlanan): {skipped_existing} | "
        f"Yeni aday: {len(results)} (Detay cekilen: {details_fetched})"
    )
    return results


def save_outputs(df: pd.DataFrame) -> None:
    """Save deduplicated DataFrame to CSV and JSON."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")
    df.to_json(JSON_PATH, orient="records", force_ascii=False, indent=2, date_format="iso")
    print("\nDosyalar kaydedildi:")
    print(f"   - CSV : {CSV_PATH.resolve()}")
    print(f"   - JSON: {JSON_PATH.resolve()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="LinkedIn Istanbul Stajyer Scraper")
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Mod 2: Son 30 gun (hours_old=720, results_wanted=100) genis tarama.",
    )
    args = parser.parse_args()

    jobs = fetch_jobs(backfill=args.backfill)
    if jobs:
        save_outputs(pd.DataFrame(jobs))


if __name__ == "__main__":
    main()
