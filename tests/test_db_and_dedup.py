"""
Verification tests for core.normalizer, core.deduplicator, and core.db_manager.
Uses a temporary SQLite database so production data is never touched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agents.scorer_agent import is_pending_detail_expired, run_scorer, score_single_job
from core.api_app import create_api_app
from core.db_manager import DBManager
from core.normalizer import normalize_company, tr_lower
from orchestrator import acquire_run_lock, evaluate_exit_code
from scrapers.linkedin import linkedin_taslak as li_mod
from scrapers.linkedin.linkedin_taslak import (
    _JobspyRateLimitHandler,
    enrich_candidates_with_details,
    fetch_linkedin_detail_description,
    parse_linkedin_detail_html,
)


class TestDBAndDedup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_tracker.db"
        self.db = DBManager(self.db_path)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_turkish_normalization_and_legal_suffixes(self) -> None:
        self.assertEqual(tr_lower("İSTANBUL"), "istanbul")
        self.assertEqual(tr_lower("ISPARTA"), "ısparta")
        self.assertEqual(
            normalize_company("JETGEL LOJİSTİK ANONİM ŞİRKETİ"),
            "jetgel lojistik",
        )
        self.assertEqual(
            normalize_company("Örnek Teknoloji San. ve Tic. Ltd. Şti."),
            "örnek teknoloji",
        )

    def test_cross_platform_merge_and_enrichment(self) -> None:
        # 1. Youthall'dan gelen ilan (kisa ozet + son basvuru tarihi var, tam aciklama yok)
        job_youthall = {
            "title": "Long-Term Intern – Data Analytics",
            "company": "Akçansa",
            "location": "İstanbul",
            "deadline": "15.12.2026",
            "short_desc": "Veri analitigi ekibimize uzun donem stajyer ariyoruz.",
            "url": "https://www.youthall.com/tr/Akcansa/long-term-intern-data-analytics_1/",
            "platform": "Youthall",
        }
        job_id_1, action_1 = self.db.upsert_job(job_youthall)
        self.assertEqual(action_1, "inserted")

        # 2. LinkedIn'den gelen ayni ilan (sirket BUYUK harf, tam aciklama var, deadline yok)
        job_linkedin = {
            "title": "Long-Term Intern - Data Analytics",
            "company": "AKÇANSA",
            "location": "Büyükçekmece, Istanbul, Türkiye",
            "date_posted": "2026-11-27T00:00:00.000",
            "job_type": "internship",
            "is_remote": False,
            "description": "Full LinkedIn job description with SQL and Python requirements.",
            "job_url": "https://www.linkedin.com/jobs/view/9999999999",
            "platform": "LinkedIn",
        }
        job_id_2, action_2 = self.db.upsert_job(job_linkedin)

        self.assertEqual(action_2, "merged")
        self.assertEqual(job_id_1, job_id_2)

        merged_row = self.db.get_job_by_id(job_id_1)
        self.assertIsNotNone(merged_row)
        assert merged_row is not None

        platforms = json.loads(merged_row["platforms_json"])
        urls = json.loads(merged_row["urls_json"])
        self.assertEqual(platforms, ["Youthall", "LinkedIn"])
        self.assertIn("Youthall", urls)
        self.assertIn("LinkedIn", urls)
        self.assertEqual(merged_row["deadline"], "2026-12-15")
        self.assertEqual(merged_row["posted_at"], "2026-11-27")
        self.assertIn("Full LinkedIn job description", merged_row["description"])

    def test_fuzzy_dedup_and_status_preservation(self) -> None:
        job_id, action = self.db.upsert_job(
            {
                "title": "Summer Internship 2027: Analytics & Insights",
                "company": "P&G Türkiye",
                "location": "İstanbul",
                "url": "https://www.youthall.com/tr/pg/analytics-insights_19/",
                "platform": "Youthall",
            }
        )
        self.assertEqual(action, "inserted")

        # Skorlama: UNSCORED -> NEW (dusuk skor olsa bile gizlenmez)
        self.db.update_job_score(job_id, 42.5, "Orta seviye eslesme")
        scored = self.db.get_job_by_id(job_id)
        self.assertEqual(scored["status"], "NEW")

        # Kullanici ilani REJECTED yapar ve sebep girer
        self.db.update_job_status(
            job_id,
            "REJECTED",
            rejection_reason="2027 yaz donemi benim mezuniyet tarihime uymuyor.",
        )

        # Ayni ilan Kariyer.net'ten tekrar gelirse fuzzy eslesir ve REJECTED statüsü ezilmez
        job_id_again, action_again = self.db.upsert_job(
            {
                "title": "Analytics & Insights Summer Internship 2027",
                "company": "P&G",
                "location": "İstanbul(Avr.)",
                "work_model": "Hibrit",
                "url": "https://www.kariyer.net/is-ilani/pg-analytics-insights-12345",
                "platform": "Kariyer.net",
            }
        )
        self.assertEqual(action_again, "merged")
        self.assertEqual(job_id_again, job_id)

        after_merge = self.db.get_job_by_id(job_id)
        self.assertEqual(after_merge["status"], "REJECTED")
        self.assertEqual(
            after_merge["rejection_reason"],
            "2027 yaz donemi benim mezuniyet tarihime uymuyor.",
        )
        self.assertEqual(after_merge["match_score"], 42.5)
        self.assertEqual(
            json.loads(after_merge["platforms_json"]),
            ["Youthall", "Kariyer.net"],
        )

    def test_applied_status_and_blacklist(self) -> None:
        self.db.add_to_blacklist("İstenmeyen Şirket A.Ş.", reason="Kotu tecrube")
        bl_id, _ = self.db.upsert_job(
            {
                "title": "Data Analyst Intern",
                "company": "İstenmeyen Şirket",
                "url": "https://example.com/job/1",
                "platform": "LinkedIn",
            }
        )
        self.assertEqual(self.db.get_job_by_id(bl_id)["status"], "BLACKLISTED")

        ok_id, _ = self.db.upsert_job(
            {
                "title": "BI Intern",
                "company": "Harika Teknoloji",
                "url": "https://example.com/job/2",
                "platform": "LinkedIn",
            }
        )
        self.db.update_job_status(ok_id, "APPLIED", note="LinkedIn uzerinden basvuruldu")

        # Tekrar geldiginde APPLIED korunmali
        ok_id_2, action_2 = self.db.upsert_job(
            {
                "title": "BI Intern",
                "company": "Harika Teknoloji",
                "url": "https://example.com/job/2",
                "platform": "LinkedIn",
            }
        )
        self.assertEqual(action_2, "merged")
        self.assertEqual(ok_id_2, ok_id)
        self.assertEqual(self.db.get_job_by_id(ok_id)["status"], "APPLIED")

    def test_linkedin_detail_html_parsing_selectors(self) -> None:
        html_markup = """
        <html><body>
          <div class="show-more-less-html__markup">
            <p>Veri Analitigi Stajyeri ariyoruz.</p>
            <ul><li>Python ve SQL bilgisi</li><li>Power BI</li></ul>
          </div>
        </body></html>
        """
        parsed = parse_linkedin_detail_html(html_markup)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertIn("Veri Analitigi Stajyeri", parsed)
        self.assertIn("Python ve SQL bilgisi", parsed)

        html_fallback = '<div data-test-id="job-details">  Detay   metni  burada. </div>'
        self.assertEqual(parse_linkedin_detail_html(html_fallback), "Detay metni burada.")

    def test_linkedin_detail_enrichment_429_graceful_stop(self) -> None:
        candidates = [
            {"title": "Intern 1", "url": "https://www.linkedin.com/jobs/view/1", "description": None},
            {"title": "Intern 2", "url": "https://www.linkedin.com/jobs/view/2", "description": None},
            {"title": "Intern 3", "url": "https://www.linkedin.com/jobs/view/3", "description": None},
        ]
        resp_ok = MagicMock(
            status_code=200,
            text='<div class="description__text">Birinci ilan tam aciklamasi</div>',
        )
        resp_429 = MagicMock(status_code=429, text="Too Many Requests")

        mock_session = MagicMock()
        mock_session.get.side_effect = [resp_ok, resp_429, resp_ok]

        fetched = enrich_candidates_with_details(
            candidates,
            max_details=10,
            session=mock_session,
            sleep_fn=lambda _: None,
        )

        # Ilk ilan doldu, 2. ilanda 429 alindi ve 3. ilana hic istek atilmadan durdu
        self.assertEqual(fetched, 1)
        self.assertEqual(candidates[0]["description"], "Birinci ilan tam aciklamasi")
        self.assertIsNone(candidates[1]["description"])
        self.assertIsNone(candidates[2]["description"])
        self.assertEqual(mock_session.get.call_count, 2)

    def test_application_outcome_stages_and_dual_filter(self) -> None:
        j1, _ = self.db.upsert_job(
            {"title": "BI Intern", "company": "Firm A", "url": "https://ex.com/a", "platform": "LinkedIn"}
        )
        j2, _ = self.db.upsert_job(
            {"title": "Data Intern", "company": "Firm B", "url": "https://ex.com/b", "platform": "LinkedIn"}
        )
        j3, _ = self.db.upsert_job(
            {"title": "Sales Intern", "company": "Firm C", "url": "https://ex.com/c", "platform": "LinkedIn"}
        )

        self.db.mark_as_applied(j1)
        self.db.mark_as_applied(j2)
        self.db.mark_as_rejected(j3, "Rol ilgisiz")

        # Varsayilan outcome ONGOING ve stage_history []
        self.assertEqual(self.db.get_job_by_id(j1)["application_outcome"], "ONGOING")
        self.assertEqual(json.loads(self.db.get_job_by_id(j1)["stage_history"]), [])

        # Firmadan red geldi (toggle)
        self.assertEqual(self.db.toggle_company_rejected(j2), "COMPANY_REJECTED")

        # Asama ekleme (birden fazla kronolojik kayit)
        h1 = self.db.add_stage_note(j1, "İK ön görüşmesi yapıldı", date_str="2026-12-15")
        h2 = self.db.add_stage_note(j1, "Teknik vaka gönderildi", date_str="2026-12-16")
        self.assertEqual(len(h1), 1)
        self.assertEqual(len(h2), 2)
        self.assertEqual(h2[1]["note"], "Teknik vaka gönderildi")

        # Ikili bagimsiz filtre kontrolu
        self.assertEqual([r["id"] for r in self.db.get_jobs_filtered("APPLIED", 0, outcomes=["ONGOING"])], [j1])
        self.assertEqual([r["id"] for r in self.db.get_jobs_filtered("APPLIED", 0, outcomes=["COMPANY_REJECTED"])], [j2])
        self.assertEqual(len(self.db.get_jobs_filtered("APPLIED", 0, outcomes=["ONGOING", "COMPANY_REJECTED"])), 2)
        self.assertEqual(self.db.get_jobs_filtered("APPLIED", 0, outcomes=[]), [])

        # Ozet metrik ayrimi: Basvurulmayan (status=REJECTED) vs Reddedilen (APPLIED+COMPANY_REJECTED)
        metrics = self.db.get_dashboard_metrics()
        self.assertEqual(metrics["applied_count"], 2)
        self.assertEqual(metrics["unapplied_count"], 1)
        self.assertEqual(metrics["company_rejected_count"], 1)

    def test_api_endpoints_company_reject_and_add_stage(self) -> None:
        job_id, _ = self.db.upsert_job(
            {"title": "Analytics Intern", "company": "API Corp", "url": "https://ex.com/api", "platform": "Youthall"}
        )
        self.db.mark_as_applied(job_id)
        api_app = create_api_app(self.db_path)

        async def call_post(path: str, payload: dict | None = None) -> tuple[int, dict]:
            body_bytes = json.dumps(payload or {}).encode("utf-8")
            sent = False
            status_code = 0
            chunks: list[bytes] = []

            async def receive() -> dict:
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body_bytes, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message: dict) -> None:
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = message["status"]
                elif message["type"] == "http.response.body":
                    chunks.append(message.get("body", b""))

            scope = {
                "type": "http",
                "method": "POST",
                "path": path,
                "headers": [(b"content-type", b"application/json")],
                "query_string": b"",
            }
            await api_app(scope, receive, send)
            return status_code, json.loads(b"".join(chunks).decode("utf-8"))

        st1, data1 = asyncio.run(call_post(f"/api/jobs/{job_id}/company-reject"))
        self.assertEqual(st1, 200)
        self.assertEqual(data1["application_outcome"], "COMPANY_REJECTED")

        # Toggle geri alma
        st2, data2 = asyncio.run(call_post(f"/api/jobs/{job_id}/company-reject"))
        self.assertEqual(st2, 200)
        self.assertEqual(data2["application_outcome"], "ONGOING")

        # Asama ekleme endpoint'i
        st3, data3 = asyncio.run(call_post(f"/api/jobs/{job_id}/add-stage", {"note": "Teknik mülakat tamamlandı"}))
        self.assertEqual(st3, 200)
        self.assertEqual(len(data3["stage_history"]), 1)
        self.assertEqual(data3["stage_history"][0]["note"], "Teknik mülakat tamamlandı")

    def test_linkedin_detail_999_and_authwall_blocking(self) -> None:
        mock_sess = MagicMock()
        mock_sess.get.return_value = MagicMock(
            status_code=999,
            url="https://www.linkedin.com/jobs/view/123",
            text="blocked",
        )
        desc, blocked = fetch_linkedin_detail_description(mock_sess, "https://www.linkedin.com/jobs/view/123")
        self.assertIsNone(desc)
        self.assertTrue(blocked)

        mock_sess.get.return_value = MagicMock(
            status_code=200,
            url="https://www.linkedin.com/authwall?trk=abc",
            text="<html>Sign in</html>",
        )
        desc2, blocked2 = fetch_linkedin_detail_description(mock_sess, "https://www.linkedin.com/jobs/view/456")
        self.assertIsNone(desc2)
        self.assertTrue(blocked2)

    def test_jobspy_rate_limit_handler(self) -> None:
        logger = logging.getLogger("jobspy.linkedin")
        handler = _JobspyRateLimitHandler()
        logger.addHandler(handler)
        try:
            logger.error("response status code 429 (blocked: use a proxy)")
        finally:
            logger.removeHandler(handler)
        self.assertTrue(handler.rate_limited)
        self.assertEqual(len(handler.messages), 1)

    def test_scorer_503_backoff_and_model_fallback(self) -> None:
        mock_client = MagicMock()
        good_json = json.dumps(
            {
                "role_score": 50,
                "work_model_score": 18,
                "location_score": 14,
                "eligibility_score": 8,
                "total_score": 90,
                "top_positive": "Veri Analitigi Rolu",
                "top_negative": "Belirgin Eksi Yok",
                "reason": "Tam uyumlu ilan.",
            }
        )
        ok_resp = MagicMock(text=good_json)
        # 4 calls fail on model 1 (1 initial + 3 retries) with 503, then model 2 succeeds
        err_503 = RuntimeError("503 UNAVAILABLE: high demand")
        mock_client.models.generate_content.side_effect = [err_503, err_503, err_503, err_503, ok_resp]

        sleeps: list[float] = []
        job = {
            "id": 1,
            "title": "Data Analyst Intern",
            "company": "Test Co",
            "location": "Maltepe, Istanbul",
            "work_model": "Hybrid",
            "employment_type": "Intern",
            "platforms_json": '["LinkedIn"]',
            "deadline": None,
            "short_description": None,
            "description": "Python, SQL, Power BI internship in Maltepe.",
        }
        res, used_model = score_single_job(mock_client, "sys", job, sleep_fn=sleeps.append)
        self.assertEqual(used_model, "gemini-3.1-flash-lite")
        self.assertEqual(res["total_score"], 90)
        self.assertEqual(len(sleeps), 3)

    def test_pending_detail_lifecycle_and_re_enrichment(self) -> None:
        jid, _ = self.db.upsert_job(
            {
                "title": "BI Intern",
                "company": "Detail Co",
                "url": "https://www.linkedin.com/jobs/view/777",
                "platform": "LinkedIn",
                "description": None,
            }
        )
        self.db.update_job_status(jid, "PENDING_DETAIL", note="Detay eksik")
        self.assertEqual(self.db.get_job_by_id(jid)["status"], "PENDING_DETAIL")

        # Sonraki kosuda detay geldiginde otomatik UNSCORED'a donmeli
        jid2, action = self.db.upsert_job(
            {
                "title": "BI Intern",
                "company": "Detail Co",
                "url": "https://www.linkedin.com/jobs/view/777",
                "platform": "LinkedIn",
                "description": "Tam is tanimi artik mevcut.",
            }
        )
        self.assertEqual(jid2, jid)
        self.assertEqual(action, "merged")
        row = self.db.get_job_by_id(jid)
        self.assertEqual(row["status"], "UNSCORED")
        self.assertEqual(row["description"], "Tam is tanimi artik mevcut.")

    def test_orchestrator_all_blocked_exit_code_and_lock(self) -> None:
        self.assertEqual(
            evaluate_exit_code([{"status": "BLOCKED"}, {"status": "BLOCKED"}, {"status": "FAILED"}]),
            1,
        )
        self.assertEqual(
            evaluate_exit_code([{"status": "BLOCKED"}, {"status": "SUCCESS"}, {"status": "PARTIAL"}]),
            0,
        )

        lock_path = Path(self.tmp_dir.name) / "test.lock"
        with acquire_run_lock(lock_path=lock_path, stale_seconds=3600):
            self.assertTrue(lock_path.exists())
            with self.assertRaises(RuntimeError):
                with acquire_run_lock(lock_path=lock_path, stale_seconds=3600):
                    pass
        self.assertFalse(lock_path.exists())

        # Eski/takili lock otomatik temizlenmeli
        lock_path.write_text("stale", encoding="utf-8")
        old_ts = os.path.getmtime(lock_path) - 9999
        os.utime(lock_path, (old_ts, old_ts))
        with acquire_run_lock(lock_path=lock_path, stale_seconds=60):
            self.assertTrue(lock_path.exists())
        self.assertFalse(lock_path.exists())

    def test_linkedin_detail_blocked_sets_partial_meta(self) -> None:
        import pandas as pd

        sample_df = pd.DataFrame(
            [
                {
                    "title": "Data Analyst Intern",
                    "company": "Mock Corp",
                    "location": "Istanbul",
                    "job_url": "https://www.linkedin.com/jobs/view/999111",
                    "job_type": "internship",
                    "description": None,
                }
            ]
        )
        li_mod.LAST_RUN_META.update({"status": "SUCCESS", "http_status": 200, "reason": ""})

        def fake_enrich(candidates, **kwargs):
            li_mod.LAST_DETAIL_BLOCKED = True
            return 0

        with patch.object(li_mod, "fetch_all_jobs", return_value=(sample_df, {"Stajyer OR Intern": 1})), patch.object(
            li_mod, "enrich_candidates_with_details", side_effect=fake_enrich
        ):
            jobs = li_mod.fetch_jobs(backfill=False, fetch_details=True)

        self.assertEqual(len(jobs), 1)
        self.assertEqual(li_mod.LAST_RUN_META["status"], "PARTIAL")
        self.assertIn("Detay cekimi", li_mod.LAST_RUN_META["reason"])

    def test_pending_detail_3_day_timeout_and_filter(self) -> None:
        jid, _ = self.db.upsert_job(
            {
                "title": "Data Science Intern",
                "company": "Timeout Co",
                "location": "Maltepe, Istanbul",
                "url": "https://www.linkedin.com/jobs/view/888777",
                "platform": "LinkedIn",
                "description": None,
            }
        )
        mock_client = MagicMock()
        scored_resp = MagicMock(
            text=json.dumps(
                {
                    "role_score": 48,
                    "work_model_score": 12,
                    "location_score": 14,
                    "eligibility_score": 7,
                    "total_score": 81,
                    "top_positive": "Veri Bilimi Rolu",
                    "top_negative": "Belirsiz",
                    "reason": "Basliktan muhafazakar puanlandi.",
                }
            )
        )
        mock_client.models.generate_content.return_value = scored_resp

        # 1. Yeni (0 gunluk) bos detayli ilan -> PENDING_DETAIL'e alinmali, LLM cagirilmamali
        count_fresh = run_scorer(db_path=self.db_path, client=mock_client, sleep_fn=lambda _: None)
        self.assertEqual(count_fresh, 0)
        self.assertEqual(mock_client.models.generate_content.call_count, 0)
        self.assertEqual(self.db.get_job_by_id(jid)["status"], "PENDING_DETAIL")
        self.assertEqual(self.db.get_dashboard_metrics()["pending_detail_count"], 1)
        self.assertEqual(len(self.db.get_jobs_filtered(status="PENDING_DETAIL", min_score=0)), 1)
        self.assertFalse(is_pending_detail_expired(self.db.get_job_by_id(jid)))

        # 2. first_seen_at 4 gun onceye cekildiginde -> zaman asimi dolar ve basliktan puanlanir
        four_days_ago = (datetime.now(timezone.utc) - timedelta(days=4)).replace(microsecond=0).isoformat()
        with self.db.get_connection() as conn:
            conn.execute("UPDATE jobs SET first_seen_at = ? WHERE id = ?", (four_days_ago, jid))

        self.assertTrue(is_pending_detail_expired(self.db.get_job_by_id(jid)))
        count_expired = run_scorer(db_path=self.db_path, client=mock_client, sleep_fn=lambda _: None)
        self.assertEqual(count_expired, 1)
        row = self.db.get_job_by_id(jid)
        self.assertEqual(row["status"], "NEW")
        self.assertEqual(row["top_negative"], "Detay Metni Eksik")
        self.assertEqual(row["match_score"], 81.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
