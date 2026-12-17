"""
Agent 2: AI Internship Scoring Engine (`agents/scorer_agent.py`).
Reads candidate profile, scoring rubric, boycott list, and rejection memory,
scores UNSCORED jobs in `data/internship_tracker.db` via Google Gemini (`google-genai`),
enforces the hard cap (`role_score < 25 -> total_score <= 45`), and persists
scores + pill badges (`top_positive`, `top_negative`) back to SQLite.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai.errors import APIError
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.db_manager import DBManager

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DB_PATH = PROJECT_ROOT / "data" / "internship_tracker.db"
PROFILE_DIR = PROJECT_ROOT / "profile"
MASTER_PROFILE_PATH = PROFILE_DIR / "master_profile.md"
MASTER_PROFILE_EXAMPLE_PATH = PROFILE_DIR / "master_profile.example.md"
SCORING_RUBRIC_PATH = PROFILE_DIR / "scoring_rubric.md"
BOYCOTT_LIST_PATH = PROFILE_DIR / "boycott_list.md"

MODEL_FALLBACK_CHAIN = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash",
]
STANDARD_DELAY_SECONDS = 4.5
FALLBACK_25_DELAY_SECONDS = 13.0
PENDING_DETAIL_TIMEOUT_DAYS = 3
RETRY_BACKOFF_SCHEDULE = (2.0, 5.0, 12.0)
RETRYABLE_CODES = (429, 500, 503, 504)
RETRYABLE_TOKENS = ("429", "500", "503", "504", "RESOURCE_EXHAUSTED", "UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED")


class JobScoreOutput(BaseModel):
    role_score: int = Field(description="A. Profil & Hedef Rol Uyumu (0-55)")
    work_model_score: int = Field(description="B. Calisma Modeli & Gun Esnekligi (0-20)")
    location_score: int = Field(description="C. Konum - Maltepe Merkezli Ulasim (0-15)")
    eligibility_score: int = Field(description="D. Uygunluk & Genel Potansiyel (0-10)")
    total_score: int = Field(description="Toplam puan (0-100)")
    top_positive: str = Field(description="Max 3-4 kelimelik yesil etiket")
    top_negative: str = Field(description="Max 3-4 kelimelik kirmizi etiket")
    reason: str = Field(description="2-3 cumlelik Turkce gerekce")


def _load_profile_bundle() -> str:
    """
    Hybrid profile loader:
    1. Local private files (profile/master_profile.md, scoring_rubric.md, boycott_list.md)
    2. SCORER_PROFILE_BUNDLE env var (GitHub Actions secret)
    3. Fallback to profile/master_profile.example.md
    """
    if (
        MASTER_PROFILE_PATH.exists()
        and SCORING_RUBRIC_PATH.exists()
        and BOYCOTT_LIST_PATH.exists()
    ):
        master_profile = MASTER_PROFILE_PATH.read_text(encoding="utf-8")
        scoring_rubric = SCORING_RUBRIC_PATH.read_text(encoding="utf-8")
        boycott_list = BOYCOTT_LIST_PATH.read_text(encoding="utf-8")
        return f"{master_profile}\n\n---\n\n{scoring_rubric}\n\n---\n\n{boycott_list}"

    bundle_env = os.getenv("SCORER_PROFILE_BUNDLE", "").strip()
    if bundle_env:
        print("[SCORER] Profil ve rubrik SCORER_PROFILE_BUNDLE ortam degiskeninden yuklendi.")
        return bundle_env

    if MASTER_PROFILE_EXAMPLE_PATH.exists():
        print("[SCORER] UYARI: Ozel profil/secret bulunamadi, master_profile.example.md kullaniliyor.")
        return MASTER_PROFILE_EXAMPLE_PATH.read_text(encoding="utf-8")

    raise FileNotFoundError(
        "Ne yerel profile/*.md dosyalari ne SCORER_PROFILE_BUNDLE ne de master_profile.example.md bulunamadi."
    )


def load_system_instruction(db: DBManager) -> str:
    """Dynamically read profile bundle and rejection memory to build system prompt."""
    profile_bundle = _load_profile_bundle()

    with db.get_connection() as conn:
        rejected_rows = conn.execute(
            """
            SELECT title, company, rejection_reason
            FROM jobs
            WHERE status = 'REJECTED'
              AND rejection_reason IS NOT NULL
              AND TRIM(rejection_reason) != ''
            ORDER BY last_seen_at DESC
            LIMIT 20
            """
        ).fetchall()

    rejection_section = ""
    if rejected_rows:
        lines = [
            f"- {r['company']} | {r['title']}: {r['rejection_reason']}"
            for r in rejected_rows
        ]
        rejection_section = (
            "\n\n## Kullanicinin Gecmis Ret Hafizasi (Sadece Gizli Istisnalar Icin)\n"
            "KURAL: Bu kayitlari YALNIZCA rubrikte yazmayan gizli istisnalar icin incele. "
            "Lokasyon, calisma saati veya teknoloji gibi rubrikte zaten puanlanan kriterler icin "
            "ASLA ikinci kez ek puan kirma.\n"
            + "\n".join(lines)
        )

    return (
        "Sen adayın kariyer hedeflerine göre staj ilanlarını 100 üzerinden puanlayan "
        "Kıdemli Kariyer Danışmanı ve Veri Analitiği Uzmanısın.\n\n"
        "Aşağıdaki profil, rubrik ve boykot dokümanlarını eksiksiz uygula:\n\n"
        f"{profile_bundle}"
        f"{rejection_section}\n\n"
        "ÇIKTI KURALLARI:\n"
        "- Yalnızca şemaya uygun JSON döndür.\n"
        "- `top_positive` ve `top_negative` en fazla 3-4 kelime olsun.\n"
        "- Eğer ilan başlığında veya metninde yalnızca engelli bireylere özel kontenjan "
        '("Engelli", "Disabled", "Inclusive" vb.) şartı varsa etik gereği `total_score = 0`, '
        '`top_negative = "Engelli Kontenjanı / Red Flag"`, `top_positive = "Değerlendirme Dışı"` döndür.\n'
        "- Doğrudan staj/çalışma pozisyonu olmayan, yalnızca eğitim/kamp/bootcamp niteliğindeki "
        "ilanlarda `role_score` en fazla 22 olabilir (böylece toplam skor <= 45 ile sınırlanır).\n"
        "- Eğer ilanın `description` alanı BOŞ ise muhafazakar puanla ve `top_negative` değerini "
        'kesinlikle "Detay Metni Eksik" yap (Red Flag şirketi/ilani değilse).\n'
        "- `reason` alanı 2-3 cümlelik net, Türkçe bir gerekçe olsun."
    )


def build_job_prompt(job: dict[str, Any]) -> str:
    """Format a single job record for Gemini evaluation."""
    desc = (job.get("description") or "").strip()
    short_desc = (job.get("short_description") or "").strip()
    has_desc = bool(desc)

    return (
        f"İlan ID: {job['id']}\n"
        f"Başlık: {job['title']}\n"
        f"Şirket: {job['company']}\n"
        f"Konum: {job['location'] or 'Belirtilmemiş'}\n"
        f"Çalışma Modeli: {job['work_model'] or 'Unknown'}\n"
        f"Çalışma Şekli: {job['employment_type'] or 'Unknown'}\n"
        f"Platformlar: {job['platforms_json']}\n"
        f"Son Başvuru: {job['deadline'] or 'Belirtilmemiş'}\n"
        f"Kısa Özet: {short_desc or '(Yok)'}\n"
        f"Tam Açıklama Durumu: {'MEVCUT' if has_desc else 'BOŞ / EKSİK'}\n"
        f"Tam Açıklama:\n{desc if has_desc else '(Açıklama metni çekilemedi; yalnızca başlık, şirket ve konuma göre değerlendir.)'}"
    )


def is_not_found_error(exc: Exception) -> bool:
    """Return True if exception indicates an unavailable/404 model name."""
    if isinstance(exc, APIError) and exc.code == 404:
        return True
    msg = str(exc)
    return "404" in msg or "NOT_FOUND" in msg


def is_retryable_error(exc: Exception) -> bool:
    """Return True if exception is a transient 429/500/503/504 API error."""
    if isinstance(exc, APIError) and exc.code in RETRYABLE_CODES:
        return True
    msg = str(exc)
    return any(tok in msg for tok in RETRYABLE_TOKENS)


def is_fallback_error(exc: Exception) -> bool:
    """Return True if exception should trigger retry or fallback to next model."""
    return is_not_found_error(exc) or is_retryable_error(exc)


def score_single_job(
    client: genai.Client,
    system_instruction: str,
    job: dict[str, Any],
    sleep_fn: Any = time.sleep,
) -> tuple[dict[str, Any], str]:
    """
    Call Gemini with per-model exponential backoff + jitter (2s, 5s, 12s) on 429/500/503/504,
    falling back across MODEL_FALLBACK_CHAIN when retries are exhausted or on 404.
    """
    prompt = build_job_prompt(job)
    last_exc: Exception | None = None

    for model_name in MODEL_FALLBACK_CHAIN:
        max_attempts = len(RETRY_BACKOFF_SCHEDULE) + 1
        for attempt in range(max_attempts):
            try:
                if model_name == "gemini-2.5-flash" and attempt == 0:
                    print(f"    [FALLBACK] {model_name} kullaniliyor, {FALLBACK_25_DELAY_SECONDS}s bekleniyor...")
                    sleep_fn(FALLBACK_25_DELAY_SECONDS)

                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        response_schema=JobScoreOutput,
                        temperature=0.1,
                    ),
                )
                parsed = json.loads(response.text)

                role_score = max(0, min(55, int(parsed["role_score"])))
                work_score = max(0, min(20, int(parsed["work_model_score"])))
                loc_score = max(0, min(15, int(parsed["location_score"])))
                elig_score = max(0, min(10, int(parsed["eligibility_score"])))
                total_score = max(0, min(100, int(parsed["total_score"])))

                # Zorunlu guvenlik kilidi: role_score < 25 -> total_score <= 45
                if role_score < 25:
                    total_score = min(total_score, 45)

                top_positive = str(parsed["top_positive"]).strip()
                top_negative = str(parsed["top_negative"]).strip()
                reason = str(parsed["reason"]).strip()

                if total_score == 0:
                    top_positive = "Değerlendirme Dışı"

                has_desc = bool((job.get("description") or "").strip())
                if not has_desc and total_score > 0:
                    top_negative = "Detay Metni Eksik"

                return {
                    "role_score": role_score,
                    "work_model_score": work_score,
                    "location_score": loc_score,
                    "eligibility_score": elig_score,
                    "total_score": total_score,
                    "top_positive": top_positive,
                    "top_negative": top_negative,
                    "reason": reason,
                }, model_name

            except Exception as exc:
                last_exc = exc
                if is_not_found_error(exc):
                    print(f"    [MODEL UYARI] {model_name} bulunamadi (404), sonraki modele geciliyor...")
                    break
                if is_retryable_error(exc):
                    if attempt < len(RETRY_BACKOFF_SCHEDULE):
                        wait_s = RETRY_BACKOFF_SCHEDULE[attempt] + random.uniform(0.0, 1.5)
                        print(
                            f"    [RETRY {attempt + 1}/{len(RETRY_BACKOFF_SCHEDULE)}] {model_name} "
                            f"gecici hata ({type(exc).__name__}), {wait_s:.1f}s bekleniyor..."
                        )
                        sleep_fn(wait_s)
                        continue
                    print(
                        f"    [MODEL UYARI] {model_name} denemeleri tukendi ({type(exc).__name__}), "
                        "sonraki modele geciliyor..."
                    )
                    break
                raise

    raise RuntimeError(f"Tum fallback modelleri basarisiz oldu: {last_exc}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Agent 2: Gemini AI Staj Ilani Puanlayici")
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Puanlanacak maksimum UNSCORED ilan sayisi (test icin).",
    )
    return parser.parse_args()


def is_pending_detail_expired(
    job: dict[str, Any],
    now: datetime | None = None,
    timeout_days: int = PENDING_DETAIL_TIMEOUT_DAYS,
) -> bool:
    """Return True if job.first_seen_at is older than or equal to timeout_days."""
    raw_ts = (job.get("first_seen_at") or "").strip()
    if not raw_ts:
        return False
    try:
        seen_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if seen_dt.tzinfo is None:
            seen_dt = seen_dt.replace(tzinfo=timezone.utc)
        ref_now = now or datetime.now(timezone.utc)
        return (ref_now - seen_dt) >= timedelta(days=timeout_days)
    except ValueError:
        return False


def run_scorer(
    limit: int | None = None,
    db_path: str | Path = DB_PATH,
    client: Any = None,
    sleep_fn: Any = time.sleep,
) -> int:
    """
    Score UNSCORED jobs and expired (>= 3 days) PENDING_DETAIL jobs.
    Fresh jobs with empty description are deferred to PENDING_DETAIL without wasting LLM calls.
    """
    load_dotenv(PROJECT_ROOT / ".env")
    if client is None:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise EnvironmentError("GEMINI_API_KEY .env icinde veya ortam degiskenlerinde bulunamadi.")
        client = genai.Client(api_key=api_key)

    db = DBManager(db_path)
    system_instruction = load_system_instruction(db)

    unscored_jobs = db.list_jobs(status="UNSCORED")
    expired_pending = [
        j for j in db.list_jobs(status="PENDING_DETAIL") if is_pending_detail_expired(j)
    ]
    queue = unscored_jobs + expired_pending
    if limit is not None:
        queue = queue[:limit]

    print(
        f"Puanlama kuyrugu: {len(queue)} ilan "
        f"(UNSCORED: {len(unscored_jobs)}, 3+ gunluk PENDING_DETAIL: {len(expired_pending)})"
    )
    if not queue:
        print("Puanlanacak yeni ilan yok.")
        return 0

    scored_results: list[dict[str, Any]] = []
    deferred_count = 0
    for idx, job in enumerate(queue, start=1):
        has_desc = bool((job.get("description") or "").strip())
        if not has_desc and not is_pending_detail_expired(job):
            if job.get("status") != "PENDING_DETAIL":
                db.update_job_status(
                    job["id"],
                    "PENDING_DETAIL",
                    note="Detay metni bos; sonraki kosuda detay cekimi yeniden denenecek.",
                )
            deferred_count += 1
            print(
                f"[{idx}/{len(queue)}] Ertelendi (PENDING_DETAIL): "
                f"#{job['id']} {job['title']} | {job['company']} (detay metni eksik)"
            )
            continue

        label = " [3G ZAMAN ASIMI - BASLIKTAN]" if not has_desc else ""
        print(f"[{idx}/{len(queue)}] Puanlaniyor{label}: #{job['id']} {job['title']} | {job['company']}")
        try:
            res, used_model = score_single_job(client, system_instruction, job, sleep_fn=sleep_fn)
            db.update_score(
                job_id=job["id"],
                score=float(res["total_score"]),
                top_positive=res["top_positive"],
                top_negative=res["top_negative"],
                reason=res["reason"],
            )
            scored_results.append(
                {
                    "id": job["id"],
                    "title": job["title"],
                    "company": job["company"],
                    "location": job["location"],
                    "model": used_model,
                    **res,
                }
            )
            print(
                f"  -> Skor: {res['total_score']}/100 "
                f"(Rol:{res['role_score']} Model:{res['work_model_score']} "
                f"Konum:{res['location_score']} Uygun:{res['eligibility_score']}) | "
                f"[+{res['top_positive']}] [-{res['top_negative']}]"
            )
        except Exception as exc:
            print(f"  -> [HATA] #{job['id']} puanlanamadi: {type(exc).__name__}: {exc}")

        if idx < len(queue):
            sleep_fn(STANDARD_DELAY_SECONDS)

    if not scored_results:
        return 0

    ranked = sorted(scored_results, key=lambda x: x["total_score"], reverse=True)

    print("\n" + "=" * 75)
    print(f"EN YUKSEK PUANLI ILK {min(7, len(ranked))} ILAN")
    print("=" * 75)
    for item in ranked[:7]:
        print(
            f"  #{item['id']} | {item['total_score']:3d}/100 | {item['title']} | {item['company']}\n"
            f"     Kirilim : Rol={item['role_score']}/55, Model={item['work_model_score']}/20, "
            f"Konum={item['location_score']}/15, Uygunluk={item['eligibility_score']}/10\n"
            f"     Etiket  : [YESIL: {item['top_positive']}] | [KIRMIZI: {item['top_negative']}]\n"
            f"     Gerekce : {item['reason']}"
        )

    print("\n" + "=" * 75)
    print(f"EN DUSUK PUANLI SON {min(5, len(ranked))} ILAN")
    print("=" * 75)
    for item in ranked[-5:]:
        print(
            f"  #{item['id']} | {item['total_score']:3d}/100 | {item['title']} | {item['company']}\n"
            f"     Kirilim : Rol={item['role_score']}/55, Model={item['work_model_score']}/20, "
            f"Konum={item['location_score']}/15, Uygunluk={item['eligibility_score']}/10\n"
            f"     Etiket  : [YESIL: {item['top_positive']}] | [KIRMIZI: {item['top_negative']}]\n"
            f"     Gerekce : {item['reason']}"
        )

    return len(scored_results)


def main() -> None:
    args = parse_args()
    run_scorer(limit=args.limit)


if __name__ == "__main__":
    main()
