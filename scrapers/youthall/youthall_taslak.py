"""
PoC Script: Youthall Full Internship Scraper (Unfiltered).
Scrapes all active internship listings from youthall.com using requests + BeautifulSoup,
deduplicates by URL, prints city-level distribution and listing summary,
and exports to CSV and JSON.
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup, Tag

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BASE_SITE = "https://www.youthall.com"
URL_TEMPLATE = "https://www.youthall.com/tr/is-ilanlari/stajyer/?page={page}"

OUTPUT_DIR = Path("data")
CSV_PATH = OUTPUT_DIR / "sample_youthall_jobs.csv"
JSON_PATH = OUTPUT_DIR / "sample_youthall_jobs.json"

MAX_PAGES = 20
PAGE_DELAY_SECONDS = 2.0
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
    "Referer": "https://www.youthall.com/tr/is-ilanlari/stajyer/",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}


def tr_lower(text: str) -> str:
    """Lowercase text safely for Turkish characters (avoids İ -> i\\u0307 bug)."""
    return text.replace("İ", "i").replace("I", "ı").lower()


def clean_whitespace(text: str) -> str:
    """Collapse internal whitespace and strip."""
    return " ".join(text.split())


def extract_tag_by_icon(card: Tag, icon_class: str) -> str:
    """Find a .jobs-tag inside .jobs-content-bottom containing an icon with icon_class."""
    for tag in card.select(".jobs-content-bottom .jobs-tag"):
        if tag.select_one(f"i.{icon_class}"):
            return clean_whitespace(tag.get_text(" ", strip=True))
    return ""


def parse_job_cards(html: str) -> list[dict[str, str]]:
    """Parse Youthall job cards from HTML."""
    soup = BeautifulSoup(html, "html.parser")
    jobs: list[dict[str, str]] = []

    for content in soup.select(".jobs-content"):
        card = content.find_parent("a", href=True)
        if not card:
            continue

        href = (card.get("href") or "").strip()
        full_url = urljoin(BASE_SITE, href) if href else ""

        title_el = content.select_one(".jobs-content-title h5")
        title = clean_whitespace(title_el.get_text(" ", strip=True)) if title_el else ""

        logo_el = content.select_one(".jobs-content-logo")
        company_alt = (logo_el.get("alt") or "").strip() if logo_el else ""
        if tr_lower(company_alt).endswith(" logo"):
            company = company_alt[:-5].strip()
        else:
            company = re.sub(r"\s+logo$", "", company_alt, flags=re.IGNORECASE).strip()

        location = extract_tag_by_icon(content, "fa-map-marker-alt")
        deadline = extract_tag_by_icon(content, "fa-clock")

        desc_el = content.select_one(".jobs-content-desc")
        short_desc = clean_whitespace(desc_el.get_text(" ", strip=True)) if desc_el else ""

        jobs.append(
            {
                "title": title,
                "company": company,
                "location": location,
                "deadline": deadline,
                "short_desc": short_desc,
                "url": full_url,
                "platform": "Youthall",
            }
        )

    return jobs


def fetch_youthall_jobs() -> tuple[list[dict[str, str]], int]:
    """Fetch all paginated Youthall internship cards up to MAX_PAGES without filtering."""
    all_jobs: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    prev_page_urls: set[str] = set()
    pages_scanned = 0

    with requests.Session() as session:
        session.headers.update(HEADERS)

        for page in range(1, MAX_PAGES + 1):
            url = URL_TEMPLATE.format(page=page)
            print(f"[Sayfa {page}] Istek gonderiliyor: {url}")

            try:
                resp = session.get(url, timeout=REQUEST_TIMEOUT)
                print(f"  -> HTTP Durum Kodu: {resp.status_code}")
            except requests.RequestException as exc:
                print(f"  -> Istek hatasi: {type(exc).__name__}: {exc}")
                LAST_RUN_META.update(
                    {
                        "status": "BLOCKED" if not all_jobs else "PARTIAL",
                        "http_status": None,
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                )
                break

            if resp.status_code != 200:
                print(f"  -> Beklenmeyen HTTP durum kodu ({resp.status_code}), durduruluyor.")
                LAST_RUN_META.update(
                    {
                        "status": "BLOCKED" if not all_jobs else "PARTIAL",
                        "http_status": resp.status_code,
                        "reason": f"HTTP {resp.status_code}",
                    }
                )
                break
            LAST_RUN_META.update({"status": "SUCCESS", "http_status": 200, "reason": ""})

            page_jobs = parse_job_cards(resp.text)
            pages_scanned += 1
            print(f"  -> Okunan ilan karti sayisi: {len(page_jobs)}")

            if not page_jobs:
                print("  -> Ilan karti kalmadi, sayfalama durduruldu.")
                break

            current_page_urls = {job["url"] for job in page_jobs if job["url"]}
            if current_page_urls and current_page_urls == prev_page_urls:
                print("  -> Onceki sayfayla ayni ilanlar dondu, sayfalama durduruldu.")
                break

            new_count = 0
            for job in page_jobs:
                job_url = job["url"]
                if job_url and job_url not in seen_urls:
                    seen_urls.add(job_url)
                    all_jobs.append(job)
                    new_count += 1
                elif not job_url:
                    all_jobs.append(job)

            print(f"  -> Yeni eklenen benzersiz kart: {new_count}")
            if new_count == 0:
                print("  -> Yeni benzersiz ilan kalmadi, sayfalama durduruldu.")
                break

            prev_page_urls = current_page_urls

            if page < MAX_PAGES:
                time.sleep(PAGE_DELAY_SECONDS)

    return all_jobs, pages_scanned


DETAIL_DELAY_SECONDS = 1.5


def _clean_multiline(text: str) -> str:
    """Normalize line-by-line whitespace and collapse excessive blank lines."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def fetch_detail_description(session: requests.Session, url: str) -> str | None:
    """Best-effort fetch of full job description from a Youthall detail page."""
    if not url:
        return None
    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return None
        soup = BeautifulSoup(resp.text, "html.parser")
        for selector in (
            "div.jd-prose.c-job_post_content",
            "div.job-detail-post",
            "section.jd-body article.jd-main",
        ):
            el = soup.select_one(selector)
            if el:
                text = _clean_multiline(el.get_text(separator="\n", strip=True))
                if text:
                    return text
    except Exception:
        return None
    return None


def fetch_jobs(fetch_details: bool = True) -> list[dict[str, Any]]:
    """Fetch all Youthall internship jobs in canonical dict format."""
    jobs, _ = fetch_youthall_jobs()

    deduped: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for job in jobs:
        job_url = job["url"]
        if job_url:
            if job_url in seen_urls:
                continue
            seen_urls.add(job_url)
        deduped.append(job)

    if fetch_details and deduped:
        with requests.Session() as session:
            session.headers.update(HEADERS)
            for idx, job in enumerate(deduped):
                job["description"] = fetch_detail_description(session, job["url"])
                if idx < len(deduped) - 1:
                    time.sleep(DETAIL_DELAY_SECONDS)

    return [
        {
            "title": job["title"],
            "company": job["company"],
            "location": job["location"],
            "work_model": "",
            "employment_type": "Stajyer",
            "description": job.get("description"),
            "short_description": job.get("short_desc") or None,
            "posted_at": None,
            "deadline": job.get("deadline") or None,
            "platform": "Youthall",
            "url": job["url"],
            "raw_metadata": {},
        }
        for job in deduped
    ]


def save_outputs(jobs: list[dict[str, str]]) -> None:
    """Overwrite CSV (utf-8-sig) and JSON outputs."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    columns = [
        "title",
        "company",
        "location",
        "deadline",
        "short_desc",
        "url",
        "platform",
    ]
    df = pd.DataFrame(jobs, columns=columns)
    df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")

    with JSON_PATH.open("w", encoding="utf-8") as f:
        json.dump(jobs, f, ensure_ascii=False, indent=2)

    print("\nDosyalar kaydedildi (uzerine yazildi):")
    print(f"  - CSV : {CSV_PATH.resolve()}")
    print(f"  - JSON: {JSON_PATH.resolve()}")


def main() -> None:
    jobs, pages_scanned = fetch_youthall_jobs()

    # url uzerinden tekillestirme garantisi
    deduped_jobs: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for job in jobs:
        job_url = job["url"]
        if job_url:
            if job_url in seen_urls:
                continue
            seen_urls.add(job_url)
        deduped_jobs.append(job)

    # Sehir bazinda dagilim (tr_lower ile gruplanip orijinal gorunum korunur)
    city_counts: Counter[str] = Counter()
    city_display: dict[str, str] = {}
    for job in deduped_jobs:
        raw_loc = job["location"].strip() or "Belirtilmemiş"
        norm_loc = tr_lower(raw_loc)
        city_counts[norm_loc] += 1
        city_display.setdefault(norm_loc, raw_loc)

    print("\n" + "=" * 70)
    print("YOUTHALL TAM CEKIM RAPORU (FILTRESIZ)")
    print("=" * 70)
    print(f"Taranan Sayfa Sayisi          : {pages_scanned}")
    print(f"Toplam Benzersiz Ilan Sayisi  : {len(deduped_jobs)}")

    print("\nSehir Bazinda Ilan Dagilimi:")
    for norm_loc, count in city_counts.most_common():
        print(f"  - {city_display[norm_loc]}: {count}")

    print("\nCekilen Tum Ilanlar (Baslik | Sirket | Konum):")
    for idx, job in enumerate(deduped_jobs, start=1):
        loc = job["location"] or "Belirtilmemiş"
        print(f"  [{idx}] {job['title']} | {job['company']} | {loc}")

    save_outputs(deduped_jobs)


if __name__ == "__main__":
    main()
