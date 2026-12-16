"""
Kariyer.net Istanbul Internship Scraper (`scrapers/kariyernet/kariyernet_taslak.py`).
Supports two modes:
  - Mode 1 (Default / Daily 48h): Scrapes recent (<= 48h) Istanbul internship postings.
  - Mode 2 (Backfill / --backfill): Scrapes all active Istanbul internship postings across all pages.
Uses `scrapers/anahtar_kelimeler.txt` as a NEGATIVE (exclude/blacklist) keyword list
with Turkish-safe normalization (`tr_lower`), skips jobs already present in SQLite
(`dedup_key` / `url`) before fetching detail pages, and returns canonical job dicts.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.normalizer import make_dedup_key, normalize_company, normalize_title

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = Path(__file__).resolve().parent
BASE_SITE = "https://www.kariyer.net"
BASE_TARGET_URL = "https://www.kariyer.net/is-ilanlari/istanbul-stajyer?ct=34,82"
DAILY_TARGET_URL = "https://www.kariyer.net/is-ilanlari/istanbul-stajyer?ct=34,82&lpst=8"
KEYWORDS_FILE = BASE_DIR.parent / "anahtar_kelimeler.txt"

OUTPUT_DIR = BASE_DIR
CSV_PATH = OUTPUT_DIR / "sample_kariyernet_jobs.csv"
JSON_PATH = OUTPUT_DIR / "sample_kariyernet_jobs.json"

MAX_PAGES_DAILY = 5
MAX_PAGES_BACKFILL = 50
DETAIL_DELAY_SECONDS = 1.5
REQUEST_TIMEOUT = 20

LAST_RUN_META: dict[str, Any] = {
    "status": "SUCCESS",
    "http_status": None,
    "reason": "",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.kariyer.net/is-ilanlari",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}


def tr_lower(text: str) -> str:
    """Lowercase text safely for Turkish characters (İ -> i, I -> ı)."""
    if not text:
        return ""
    return text.replace("İ", "i").replace("I", "ı").lower()


def load_exclude_rules(path: Path) -> list[tuple[str, re.Pattern[str] | None]]:
    """Load NEGATIVE (exclude) keyword rules from anahtar_kelimeler.txt using tr_lower()."""
    if not path.exists():
        raise FileNotFoundError(f"Haric tutma kelime dosyasi bulunamadi: {path}")

    raw_text = path.read_text(encoding="utf-8")
    rules: list[tuple[str, re.Pattern[str] | None]] = []
    seen: set[str] = set()

    for line in raw_text.splitlines():
        for part in line.split(","):
            raw_kw = tr_lower(part).strip()
            if not raw_kw or raw_kw in seen:
                continue
            seen.add(raw_kw)

            if raw_kw.endswith("*"):
                clean_kw = raw_kw[:-1].strip()
                if clean_kw:
                    pattern = re.compile(rf"\b{re.escape(clean_kw)}\b")
                    rules.append((clean_kw, pattern))
            else:
                rules.append((raw_kw, None))

    return rules


def is_excluded_title(title: str, exclude_rules: list[tuple[str, re.Pattern[str] | None]]) -> bool:
    """
    Return True if title contains any excluded/blacklisted keyword.
    Checks both Turkish tr_lower (İ->i, I->ı) and standard English lower()
    so uppercase English titles like 'SOCIAL MEDIA' or 'MARKETING' also match.
    """
    candidates = (tr_lower(title), (title or "").lower())
    for text in candidates:
        for kw, pattern in exclude_rules:
            if pattern is not None:
                if pattern.search(text):
                    return True
            elif kw in text:
                return True
    return False


def is_within_48h(ad_date_text: str) -> bool:
    """
    Return True if Kariyer.net card date label represents a posting/update
    within the last 48 hours (e.g., '4 saat', 'update 9 saat', 'bugün', 'dün', '1 gün', '2 gün').
    """
    norm = tr_lower(ad_date_text).strip()
    if not norm:
        return True
    if any(tok in norm for tok in ("dakika", "saat", "bugün", "dün", "yeni", "az önce")):
        return True
    match = re.search(r"(\d+)\s*gün", norm)
    if match:
        days = int(match.group(1))
        return days <= 2
    return False


def extract_text(card: BeautifulSoup, selector: str) -> str:
    """Safely extract stripped text for a CSS selector inside a job card."""
    el = card.select_one(selector)
    return el.get_text(" ", strip=True) if el else ""


def parse_job_cards(html: str) -> tuple[list[dict[str, str]], BeautifulSoup]:
    """Parse ad-card-item elements from HTML into structured job dicts."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select('a[data-test="ad-card-item"]')
    jobs: list[dict[str, str]] = []

    for card in cards:
        href = (card.get("href") or "").strip()
        full_url = urljoin(BASE_SITE, href) if href else ""

        jobs.append(
            {
                "title": extract_text(card, '[data-test="ad-card-title"]'),
                "company": extract_text(card, '[data-test="subtitle"]'),
                "location": extract_text(card, '[data-test="location"]'),
                "work_model": extract_text(card, '[data-test="work-model"]'),
                "employment_type": extract_text(card, '[data-test="text"]') or "Stajyer",
                "ad_date": extract_text(card, '[data-test="ad-date"]'),
                "url": full_url,
                "platform": "Kariyer.net",
            }
        )

    return jobs, soup


def find_next_page_url(soup: BeautifulSoup, current_page: int, base_url: str) -> str | None:
    """Find the next pagination URL (cp=current_page+1) if available."""
    next_cp = f"cp={current_page + 1}"
    for link in soup.select("a[href]"):
        href = (link.get("href") or "").strip()
        if next_cp in href:
            return urljoin(BASE_SITE, href)

    next_btn = soup.select_one('[data-test="pagination-next"], a[rel="next"]')
    if next_btn and "disabled" not in (next_btn.get("class") or []):
        href = (next_btn.get("href") or "").strip()
        if href:
            return urljoin(BASE_SITE, href)
        return f"{base_url}&cp={current_page + 1}"

    return None


def diagnose_empty_response(resp: requests.Response, html: str) -> None:
    """Print diagnostic details when 0 job cards are parsed or request is blocked."""
    soup = BeautifulSoup(html, "html.parser")
    page_title = soup.title.get_text(strip=True) if soup.title else "(Baslik yok)"
    lower_html = html.lower()

    print("\n[TESHIS BILGISI]")
    print(f"  - HTTP Durum Kodu : {resp.status_code}")
    print(f"  - Son URL         : {resp.url}")
    print(f"  - Yanit Boyutu    : {len(html)} karakter")
    print(f"  - Sayfa Basligi   : {page_title}")

    if resp.status_code in (403, 429, 503) or "cloudflare" in lower_html or "cf-browser-verification" in lower_html:
        print("  - Olasi Neden     : Anti-bot / Cloudflare veya WAF engeli tespit edildi.")
    elif "__nuxt" in lower_html or "__next" in lower_html or 'id="app"' in lower_html:
        print("  - Olasi Neden     : Sayfa istemci tarafli (JavaScript/SPA) yukleniyor olabilir.")
    else:
        print("  - Olasi Neden     : Hedef secici ('a[data-test=\"ad-card-item\"]') HTML icinde eslesmedi.")


def fetch_kariyernet_jobs(backfill: bool = False) -> tuple[list[dict[str, str]], int | None]:
    """
    Fetch paginated job cards from Kariyer.net.
    - backfill=False (Mode 1 - Daily 48h): Scans DAILY_TARGET_URL up to MAX_PAGES_DAILY.
    - backfill=True  (Mode 2 - Backfill):  Scans BASE_TARGET_URL across all pages up to MAX_PAGES_BACKFILL.
    """
    base_url = BASE_TARGET_URL if backfill else DAILY_TARGET_URL
    max_pages = MAX_PAGES_BACKFILL if backfill else MAX_PAGES_DAILY
    mode_label = "MOD 2 (BACKFILL - TUM ILANLAR)" if backfill else "MOD 1 (GUNLUK 48 SAAT)"
    print(f"[KARIYER.NET] Calisma Modu: {mode_label}")

    all_jobs: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    last_status: int | None = None
    next_url: str | None = base_url

    with requests.Session() as session:
        session.headers.update(HEADERS)

        for page in range(1, max_pages + 1):
            if not next_url:
                break

            print(f"[Sayfa {page}] Istek gonderiliyor: {next_url}")
            try:
                resp = session.get(next_url, timeout=REQUEST_TIMEOUT)
                last_status = resp.status_code
                print(f"  -> HTTP Durum Kodu: {resp.status_code}")
            except requests.RequestException as exc:
                print(f"  -> Istek hatasi: {type(exc).__name__}: {exc}")
                break

            if resp.status_code != 200:
                diagnose_empty_response(resp, resp.text)
                break

            page_jobs, soup = parse_job_cards(resp.text)
            print(f"  -> Okunan ilan karti sayisi: {len(page_jobs)}")

            if not page_jobs:
                if page == 1:
                    diagnose_empty_response(resp, resp.text)
                break

            new_count = 0
            for job in page_jobs:
                url = job["url"]
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    all_jobs.append(job)
                    new_count += 1
                elif not url:
                    all_jobs.append(job)

            print(f"  -> Yeni eklenen benzersiz kart: {new_count}")

            next_url = find_next_page_url(soup, page, base_url)
            if new_count == 0 or not next_url:
                print("  -> Sonraki sayfa bulunamadi veya yeni ilan yok, sayfalama durduruldu.")
                break

            if page < max_pages:
                delay = random.uniform(2.5, 4.5)
                print(f"  -> Sayfalar arasi gecikme: {delay:.2f} saniye bekleniyor...")
                time.sleep(delay)

    return all_jobs, last_status


def fetch_detail_description(session: requests.Session, url: str) -> str | None:
    """Best-effort fetch of full job description from a Kariyer.net detail page."""
    if not url:
        return None
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return None
        soup = BeautifulSoup(resp.text, "html.parser")
        for selector in (
            '[data-test="job-detail-description"]',
            ".job-detail-text",
            ".detail-content",
            '[data-test="qualifications"]',
            "main",
        ):
            el = soup.select_one(selector)
            if el:
                text = " ".join(el.get_text(" ", strip=True).split())
                if len(text) > 80:
                    return text
    except Exception:
        return None
    return None


def fetch_jobs(
    fetch_details: bool = True,
    backfill: bool = False,
    existing_dedup_keys: set[str] | None = None,
    existing_urls: set[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Fetch Kariyer.net Istanbul internship jobs in canonical dict format.
    - Excludes titles matching negative keywords in `scrapers/anahtar_kelimeler.txt`.
    - In Daily mode (backfill=False), keeps only postings/updates within 48 hours.
    - Skips jobs already present in `existing_dedup_keys` or `existing_urls`
      so detail pages are never fetched for known listings.
    """
    exclude_rules = load_exclude_rules(KEYWORDS_FILE)
    raw_jobs, last_status = fetch_kariyernet_jobs(backfill=backfill)

    if last_status in (403, 429, 503) or last_status is None:
        if not raw_jobs:
            LAST_RUN_META.update(
                {
                    "status": "BLOCKED",
                    "http_status": last_status,
                    "reason": f"HTTP {last_status} engeli veya erisim hatasi",
                }
            )
        else:
            LAST_RUN_META.update(
                {
                    "status": "PARTIAL",
                    "http_status": last_status,
                    "reason": f"Kismi cekim sonrasi HTTP {last_status}",
                }
            )
    elif last_status != 200:
        LAST_RUN_META.update(
            {
                "status": "BLOCKED" if not raw_jobs else "PARTIAL",
                "http_status": last_status,
                "reason": f"Beklenmeyen HTTP {last_status}",
            }
        )
    else:
        LAST_RUN_META.update(
            {
                "status": "SUCCESS",
                "http_status": 200,
                "reason": "",
            }
        )

    date_filtered_out = 0
    excluded_by_keyword = 0
    skipped_existing = 0
    candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    known_keys = existing_dedup_keys or set()
    known_urls = existing_urls or set()

    for job in raw_jobs:
        if not backfill and not is_within_48h(job.get("ad_date", "")):
            date_filtered_out += 1
            continue

        if is_excluded_title(job["title"], exclude_rules):
            excluded_by_keyword += 1
            continue

        url = job["url"]
        if url:
            if url in seen_urls:
                continue
            seen_urls.add(url)

        d_key = make_dedup_key(
            normalize_company(job["company"]),
            normalize_title(job["title"]),
        )
        if (d_key and d_key in known_keys) or (url and url in known_urls):
            skipped_existing += 1
            continue

        candidates.append(job)

    print(
        f"[KARIYER.NET OZET] Ham: {len(raw_jobs)} | "
        f"48s disi elenen: {date_filtered_out} | "
        f"Negatif kelimeyle reddedilen: {excluded_by_keyword} | "
        f"DB'de mevcut (atlanan): {skipped_existing} | "
        f"Yeni aday: {len(candidates)}"
    )

    if fetch_details and candidates:
        with requests.Session() as session:
            session.headers.update(HEADERS)
            for idx, job in enumerate(candidates):
                job["description"] = fetch_detail_description(session, job["url"])
                if idx < len(candidates) - 1:
                    time.sleep(DETAIL_DELAY_SECONDS)

    return [
        {
            "title": job["title"],
            "company": job["company"],
            "location": job["location"],
            "work_model": job["work_model"],
            "employment_type": job["employment_type"],
            "description": job.get("description"),
            "short_description": None,
            "posted_at": None,
            "deadline": None,
            "platform": "Kariyer.net",
            "url": job["url"],
            "raw_metadata": {"ad_date": job.get("ad_date", "")},
        }
        for job in candidates
    ]


def fetch_jobs_backfill(
    fetch_details: bool = True,
    existing_dedup_keys: set[str] | None = None,
    existing_urls: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Convenience wrapper for Mode 2 (all active Istanbul internship postings)."""
    return fetch_jobs(
        fetch_details=fetch_details,
        backfill=True,
        existing_dedup_keys=existing_dedup_keys,
        existing_urls=existing_urls,
    )


def save_outputs(jobs: list[dict[str, Any]]) -> None:
    """Save filtered & deduplicated jobs to CSV (utf-8-sig) and JSON."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    columns = [
        "title",
        "company",
        "location",
        "work_model",
        "employment_type",
        "url",
        "platform",
    ]
    df = pd.DataFrame(jobs, columns=columns)
    df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")

    with JSON_PATH.open("w", encoding="utf-8") as f:
        json.dump(jobs, f, ensure_ascii=False, indent=2)

    print("\nDosyalar kaydedildi:")
    print(f"  - CSV : {CSV_PATH.resolve()}")
    print(f"  - JSON: {JSON_PATH.resolve()}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Kariyer.net Istanbul Stajyer Scraper")
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Mod 2: Tarih kisiti olmadan tum sayfalari tara.",
    )
    parser.add_argument(
        "--no-details",
        action="store_true",
        help="Detay sayfalarina istek atmadan sadece liste kartlarini test et.",
    )
    args = parser.parse_args()

    exclude_rules = load_exclude_rules(KEYWORDS_FILE)
    print(f"Yuklenen negatif (haric tutma) kelime sayisi ({KEYWORDS_FILE}): {len(exclude_rules)}")
    print(f"  -> Kelimeler: {[kw for kw, _ in exclude_rules]}")

    jobs = fetch_jobs(fetch_details=not args.no_details, backfill=args.backfill)

    print("\n" + "=" * 70)
    print("KARIYER.NET TANI RAPORU")
    print("=" * 70)
    print(f"Filtrelerden Gecen Yeni Ilan Sayisi : {len(jobs)}")
    for idx, job in enumerate(jobs[:5], start=1):
        print(f"  [{idx}] {job['title']} | {job['company']} | {job['location']} | {job['work_model']}")
        print(f"      {job['url']}")

    save_outputs(jobs)


if __name__ == "__main__":
    main()
