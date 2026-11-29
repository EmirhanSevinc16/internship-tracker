"""
PoC Script: Kariyer.net Istanbul Job Listings Scraper.
Reads target URL & selectors from `kariyer.net_notlar` (reference) and keywords
from `anahtar_kelimeler.txt`, fetches listing pages with requests + BeautifulSoup,
filters by title keywords, deduplicates by URL, and exports to CSV and JSON.
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = Path(__file__).resolve().parent
BASE_SITE = "https://www.kariyer.net"
TARGET_URL = "https://www.kariyer.net/is-ilanlari/istanbul-yeni?ct=34,82&date=1g"
KEYWORDS_FILE = BASE_DIR.parent / "anahtar_kelimeler.txt"

OUTPUT_DIR = BASE_DIR
CSV_PATH = OUTPUT_DIR / "sample_kariyernet_jobs.csv"
JSON_PATH = OUTPUT_DIR / "sample_kariyernet_jobs.json"

MAX_PAGES = 5
PAGE_DELAY_SECONDS = 2.5
REQUEST_TIMEOUT = 20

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
    if not text:
        return ""
    return text.replace("İ", "i").replace("I", "ı").lower()


def load_keyword_rules(path: Path) -> list[tuple[str, re.Pattern[str] | None]]:
    """Load keyword rules from file using tr_lower() and '*' word-boundary support."""
    if not path.exists():
        raise FileNotFoundError(f"Anahtar kelime dosyasi bulunamadi: {path}")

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
                "employment_type": extract_text(card, '[data-test="text"]'),
                "url": full_url,
                "platform": "Kariyer.net",
            }
        )

    return jobs, soup


def has_next_page(soup: BeautifulSoup, current_page: int) -> bool:
    """Check pagination links/buttons to determine whether a next page exists."""
    next_cp = f"cp={current_page + 1}"
    for link in soup.select("a[href]"):
        if next_cp in (link.get("href") or ""):
            return True
    next_btn = soup.select_one('[data-test="pagination-next"], a[rel="next"]')
    if next_btn and "disabled" not in (next_btn.get("class") or []):
        return True
    return False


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
    elif "__nuxt" in lower_html or "__next" in lower_html or "id=\"app\"" in lower_html:
        print("  - Olasi Neden     : Sayfa istemci tarafli (JavaScript/SPA) yukleniyor olabilir; statik HTML icinde ilan karti bulunamadi.")
    else:
        print("  - Olasi Neden     : Hedef secici ('a[data-test=\"ad-card-item\"]') HTML icinde eslesmedi veya sonuc bos.")


def matches_keywords(title: str, rules: list[tuple[str, re.Pattern[str] | None]]) -> bool:
    """Return True if tr_lower(title) matches at least one keyword rule."""
    norm_title = tr_lower(title)
    for kw, pattern in rules:
        if pattern is not None:
            if pattern.search(norm_title):
                return True
        elif kw in norm_title:
            return True
    return False


def fetch_kariyernet_jobs() -> tuple[list[dict[str, str]], int | None]:
    """Fetch paginated job cards from Kariyer.net."""
    all_jobs: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    last_status: int | None = None

    with requests.Session() as session:
        session.headers.update(HEADERS)

        for page in range(1, MAX_PAGES + 1):
            page_url = TARGET_URL if page == 1 else f"{TARGET_URL}&cp={page}"
            print(f"[Sayfa {page}] Istek gonderiliyor: {page_url}")

            try:
                resp = session.get(page_url, timeout=REQUEST_TIMEOUT)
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

            if new_count == 0 or not has_next_page(soup, page):
                print("  -> Sonraki sayfa bulunamadi veya yeni ilan yok, sayfalama durduruldu.")
                break

            if page < MAX_PAGES:
                print(f"  -> Sayfalar arasi gecikme: {PAGE_DELAY_SECONDS} saniye bekleniyor...")
                time.sleep(PAGE_DELAY_SECONDS)

    return all_jobs, last_status


DETAIL_DELAY_SECONDS = 1.5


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


def fetch_jobs(fetch_details: bool = True) -> list[dict[str, Any]]:
    """Fetch filtered, deduplicated Kariyer.net jobs in canonical dict format."""
    rules = load_keyword_rules(KEYWORDS_FILE)
    raw_jobs, _ = fetch_kariyernet_jobs()
    filtered_jobs = [job for job in raw_jobs if matches_keywords(job["title"], rules)]

    deduped: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for job in filtered_jobs:
        url = job["url"]
        if url:
            if url in seen_urls:
                continue
            seen_urls.add(url)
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
            "work_model": job["work_model"],
            "employment_type": job["employment_type"],
            "description": job.get("description"),
            "short_description": None,
            "posted_at": None,
            "deadline": None,
            "platform": "Kariyer.net",
            "url": job["url"],
            "raw_metadata": {},
        }
        for job in deduped
    ]


def save_outputs(jobs: list[dict[str, str]]) -> None:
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
    rules = load_keyword_rules(KEYWORDS_FILE)
    exact_count = sum(1 for _, pat in rules if pat is not None)
    print(f"Yuklenen anahtar kelime kurali ({KEYWORDS_FILE}): {len(rules)} ({exact_count} tam kelime '*')")

    raw_jobs, last_status = fetch_kariyernet_jobs()
    filtered_jobs = [job for job in raw_jobs if matches_keywords(job["title"], rules)]

    # url uzerinden tekillestirme garantisi
    deduped_jobs: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for job in filtered_jobs:
        url = job["url"]
        if url:
            if url in seen_urls:
                continue
            seen_urls.add(url)
        deduped_jobs.append(job)

    print("\n" + "=" * 70)
    print("KARIYER.NET PoC TANI RAPORU")
    print("=" * 70)
    print(f"Son HTTP Durum Kodu                 : {last_status}")
    print(f"Toplam Okunan Ham Ilan Karti Sayisi : {len(raw_jobs)}")
    print(f"Anahtar Kelime Filtresinden Gecen   : {len(deduped_jobs)}")

    if deduped_jobs:
        print("\nOrnek Ilanlar (Ilk 5):")
        for idx, job in enumerate(deduped_jobs[:5], start=1):
            print(f"  [{idx}] {job['title']} | {job['company']} | {job['location']} | {job['work_model']} | {job['employment_type']}")
            print(f"      {job['url']}")
    else:
        print("\n[UYARI] Filtre sonrasinda veya kazima asamasinda eslesen ilan bulunamadi.")

    save_outputs(deduped_jobs)


if __name__ == "__main__":
    main()
