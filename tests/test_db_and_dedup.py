"""
Verification tests for core.normalizer, core.deduplicator, and core.db_manager.
Uses a temporary SQLite database so production data is never touched.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.db_manager import DBManager
from core.normalizer import normalize_company, tr_lower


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
