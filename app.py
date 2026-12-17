"""
slothUI-inspired Internship Tracker Decision Support Interface (`app.py`).
Connects to `data/internship_tracker.db` with live Google Drive Pull/Push sync,
optional APP_PASSWORD gate, pill filter bar, and mobile-responsive listing cards.
"""

from __future__ import annotations

import html
import json
import os
from pathlib import Path
from typing import Any

import streamlit as st
from dotenv import load_dotenv

from core.db_manager import DBManager
from sync.drive_sync import pull_db, push_db

load_dotenv()

DB_PATH = "data/internship_tracker.db"
REJECT_PRESETS = [
    "Konum / Ulaşım",
    "Tam Zamanlı / Gün Uyumsuz",
    "Rol İlgisiz",
    "Sınıf / Sigorta Şartı",
    "Diğer",
]

st.set_page_config(
    page_title="Internship Tracker",
    layout="wide",
    initial_sidebar_state="collapsed",
)


def _bootstrap_secrets_to_env() -> None:
    """Copy Streamlit Cloud secrets into os.environ when not already set."""
    for key in ("APP_PASSWORD", "GOOGLE_SERVICE_ACCOUNT_JSON"):
        if not os.environ.get(key):
            try:
                val = st.secrets.get(key)
                if val:
                    os.environ[key] = str(val)
            except Exception:
                pass


def inject_sloth_ui_css() -> None:
    """Inject slothUI Listing Card typography, colors, pill badges, and mobile rules."""
    st.markdown(
        """
        <style>
        @import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@500;700&family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap');

        :root {
            --bg-page: #F4F5F7;
            --bg-surface: #FFFFFF;
            --border-subtle: #E5E7EB;
            --text-primary: #111827;
            --text-secondary: #6B7280;
            --accent-indigo: #4F46E5;
            --accent-indigo-hover: #4338CA;
        }

        html, body, [data-testid="stAppViewContainer"], [class*="css"] {
            font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif;
            background-color: var(--bg-page);
            color: var(--text-primary);
        }

        header[data-testid="stHeader"], #MainMenu, footer {
            display: none !important;
        }

        .block-container {
            max-width: 1120px;
            padding-top: 1.5rem !important;
            padding-bottom: 3rem !important;
        }

        /* Card & Filter Bar containers */
        div[data-testid="stVerticalBlockBorderWrapper"] {
            background-color: var(--bg-surface) !important;
            border: 1px solid var(--border-subtle) !important;
            border-radius: 16px !important;
            box-shadow: 0 2px 10px rgba(17, 24, 39, 0.04) !important;
            padding: 16px 20px !important;
            margin-bottom: 12px !important;
        }

        /* Search input */
        div[data-testid="stTextInput"] input {
            border-radius: 9999px !important;
            border: 1px solid var(--border-subtle) !important;
            background-color: var(--bg-surface) !important;
            padding: 0.65rem 1.15rem !important;
            min-height: 44px !important;
            font-size: 0.95rem !important;
        }

        /* Buttons */
        button[data-testid="stBaseButton-primary"] {
            background-color: var(--accent-indigo) !important;
            border: 1px solid var(--accent-indigo) !important;
            color: #FFFFFF !important;
            border-radius: 9999px !important;
            min-height: 44px !important;
            font-weight: 600 !important;
            transition: background-color 0.15s ease;
        }
        button[data-testid="stBaseButton-primary"]:hover {
            background-color: var(--accent-indigo-hover) !important;
            border-color: var(--accent-indigo-hover) !important;
        }
        button[data-testid="stBaseButton-secondary"] {
            background-color: var(--bg-surface) !important;
            border: 1px solid var(--border-subtle) !important;
            color: var(--text-primary) !important;
            border-radius: 9999px !important;
            min-height: 44px !important;
            font-weight: 600 !important;
        }
        button[data-testid="stBaseButton-secondary"]:hover {
            background-color: #F9FAFB !important;
            border-color: #D1D5DB !important;
        }

        /* Monogram & Badges */
        .sloth-monogram {
            width: 52px;
            height: 52px;
            border-radius: 12px;
            background-color: #EEF2FF;
            color: #4338CA;
            display: flex;
            align-items: center;
            justify-content: center;
            font-weight: 700;
            font-size: 1rem;
            letter-spacing: 0.04em;
            margin-bottom: 8px;
        }
        .sloth-platform-pill {
            display: inline-block;
            background-color: #F3F4F6;
            color: #374151;
            border: 1px solid #E5E7EB;
            border-radius: 9999px;
            padding: 2px 10px;
            font-size: 0.74rem;
            font-weight: 600;
            margin: 2px 4px 2px 0;
        }
        .sloth-title-link {
            color: #111827 !important;
            text-decoration: none !important;
            font-size: 1.12rem;
            font-weight: 700;
            line-height: 1.35;
        }
        .sloth-title-link:hover {
            color: #4F46E5 !important;
            text-decoration: underline !important;
        }
        .sloth-subtitle {
            color: #6B7280;
            font-size: 0.9rem;
            margin: 4px 0 10px 0;
        }
        .sloth-star-score {
            font-family: 'JetBrains Mono', monospace;
            font-variant-numeric: tabular-nums;
            font-size: 0.85rem;
            font-weight: 700;
            color: #111827;
            margin-right: 8px;
        }
        .sloth-badge-pos {
            display: inline-block;
            background-color: #ECFDF5;
            color: #065F46;
            border: 1px solid #A7F3D0;
            border-radius: 9999px;
            padding: 3px 11px;
            font-size: 0.78rem;
            font-weight: 600;
            margin: 2px 6px 2px 0;
        }
        .sloth-badge-neg {
            display: inline-block;
            background-color: #FEF2F2;
            color: #991B1B;
            border: 1px solid #FECACA;
            border-radius: 9999px;
            padding: 3px 11px;
            font-size: 0.78rem;
            font-weight: 600;
            margin: 2px 6px 2px 0;
        }
        .sloth-score-box {
            text-align: right;
            margin-bottom: 10px;
        }
        .sloth-score-num {
            font-family: 'JetBrains Mono', monospace;
            font-variant-numeric: tabular-nums;
            font-size: 2rem;
            font-weight: 700;
            line-height: 1;
            color: #111827;
        }
        .sloth-score-denom {
            font-family: 'JetBrains Mono', monospace;
            font-variant-numeric: tabular-nums;
            font-size: 0.82rem;
            color: #6B7280;
        }
        .sloth-header-row {
            display: flex;
            justify-content: space-between;
            align-items: baseline;
            flex-wrap: wrap;
            gap: 8px;
            margin: 6px 0 12px 0;
        }
        .sloth-result-counter {
            font-size: 0.95rem;
            font-weight: 600;
            color: #111827;
        }
        .sloth-metrics-inline {
            font-family: 'JetBrains Mono', monospace;
            font-variant-numeric: tabular-nums;
            font-size: 0.82rem;
            color: #6B7280;
        }

        @media (max-width: 768px) {
            .block-container {
                padding-left: 0.8rem !important;
                padding-right: 0.8rem !important;
            }
            .sloth-score-box {
                text-align: left;
                margin-top: 8px;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def render_login_gate() -> None:
    """Render clean slothUI login card if APP_PASSWORD is configured."""
    app_password = os.environ.get("APP_PASSWORD", "").strip()
    if not app_password or st.session_state.get("authenticated"):
        return

    _, center_col, _ = st.columns([1, 1.4, 1])
    with center_col:
        with st.container(border=True):
            st.markdown("### Internship Tracker")
            st.caption("Karar destek arayüzüne erişmek için parolanızı girin.")
            entered = st.text_input("Parola", type="password", placeholder="Parola")
            if st.button("Giriş Yap", type="primary", use_container_width=True):
                if entered == app_password:
                    st.session_state["authenticated"] = True
                    st.rerun()
                else:
                    st.error("Parola hatalı.")
    st.stop()


def sync_pull_safe(force: bool = False) -> None:
    """Pull latest DB from Google Drive on first load or manual refresh."""
    if not force and st.session_state.get("drive_pulled"):
        return
    try:
        pull_db(DB_PATH)
        st.session_state["drive_pulled"] = True
        st.session_state["sync_notice"] = ("success", "Google Drive ile eşitlendi.")
    except Exception as exc:
        st.session_state["drive_pulled"] = True
        st.session_state["sync_notice"] = ("warning", f"Lokal veritabanı kullanılıyor ({type(exc).__name__}).")


def sync_push_safe() -> None:
    """Push updated DB back to Google Drive after user action."""
    try:
        push_db(DB_PATH)
        st.session_state["sync_notice"] = ("success", "Değişiklik kaydedildi ve Google Drive'a yüklendi.")
    except Exception as exc:
        st.session_state["sync_notice"] = ("warning", f"Lokal kaydedildi; Drive yükleme başarısız ({type(exc).__name__}).")


def make_monogram(company: str) -> str:
    """Extract 2-3 uppercase initials for the left monogram block."""
    words = [w for w in (company or "").replace("&", " ").split() if w]
    if not words:
        return "STJ"
    if len(words) == 1:
        return words[0][:3].upper()
    return "".join(w[0] for w in words[:3]).upper()


def pick_primary_url(urls_json: str) -> str:
    """Return the first available job URL from urls_json."""
    try:
        urls = json.loads(urls_json or "{}")
        if isinstance(urls, dict):
            for u in urls.values():
                if u:
                    return str(u)
    except Exception:
        pass
    return "#"


def parse_platforms(platforms_json: str) -> list[str]:
    try:
        vals = json.loads(platforms_json or "[]")
        return [str(v) for v in vals] if isinstance(vals, list) else []
    except Exception:
        return []


def parse_stage_history(stage_history_json: str | None) -> list[dict[str, str]]:
    """Parse stage_history JSON list safely."""
    try:
        vals = json.loads(stage_history_json or "[]")
        return vals if isinstance(vals, list) else []
    except Exception:
        return []


def render_job_card(db: DBManager, job: dict[str, Any]) -> None:
    """Render a single slothUI-styled job listing card."""
    job_id = int(job["id"])
    title = html.escape(job.get("title") or "Başlıksız İlan")
    company = html.escape(job.get("company") or "Bilinmeyen Şirket")
    location = html.escape(job.get("location") or "Konum Belirtilmemiş")
    work_model = html.escape(job.get("work_model") or "Unknown")
    score = int(round(job.get("match_score") or 0))
    top_pos = html.escape(job.get("top_positive") or "Değerlendirme Bekleniyor")
    top_neg = html.escape(job.get("top_negative") or "Belirgin Eksi Yok")
    primary_url = html.escape(pick_primary_url(job.get("urls_json", "{}")))
    platforms = parse_platforms(job.get("platforms_json", "[]"))
    monogram = html.escape(make_monogram(job.get("company") or ""))

    platform_pills_html = "".join(
        f'<span class="sloth-platform-pill">{html.escape(p)}</span>' for p in platforms
    )

    with st.container(border=True):
        col_left, col_mid, col_right = st.columns([1.15, 5.3, 2.05], gap="medium")

        with col_left:
            st.markdown(
                f'<div class="sloth-monogram">{monogram}</div><div>{platform_pills_html}</div>',
                unsafe_allow_html=True,
            )

        with col_mid:
            status = job.get("status", "NEW")
            has_desc = bool((job.get("description") or "").strip())
            first_seen_date = str(job.get("first_seen_at") or "")[:10]

            meta_line = f"{company} • {location}"
            if work_model and work_model != "Unknown":
                meta_line += f" • {work_model}"
            if job.get("deadline"):
                meta_line += f" • Son: {html.escape(str(job['deadline']))}"
            if status == "PENDING_DETAIL" and first_seen_date:
                meta_line += f" • İlk Görülme: {html.escape(first_seen_date)}"

            if status == "PENDING_DETAIL":
                badges_html = (
                    '<span class="sloth-platform-pill">Detay Bekleniyor</span>'
                    f'<a class="sloth-platform-pill" href="{primary_url}" target="_blank" rel="noopener noreferrer" '
                    'style="text-decoration:none; color:#4F46E5; border-color:#C7D2FE; background:#EEF2FF;">İlana Git ↗</a>'
                )
            else:
                no_detail_badge = (
                    '<span class="sloth-platform-pill" style="background:#FFFBEB; color:#92400E; border-color:#FDE68A;">'
                    'Detay Yok (Başlıktan)</span>'
                    if not has_desc
                    else ""
                )
                badges_html = (
                    f'<span class="sloth-star-score">★ {score}/100</span>'
                    f'<span class="sloth-badge-pos">✓ {top_pos}</span>'
                    f'<span class="sloth-badge-neg">✕ {top_neg}</span>'
                    f"{no_detail_badge}"
                )

            st.markdown(
                f"""
                <div>
                    <a class="sloth-title-link" href="{primary_url}" target="_blank" rel="noopener noreferrer">{title} ↗</a>
                    <div class="sloth-subtitle">{meta_line}</div>
                    <div>{badges_html}</div>
                </div>
                """,
                unsafe_allow_html=True,
            )

        with col_right:
            status = job.get("status", "NEW")
            if status == "PENDING_DETAIL":
                st.markdown(
                    """
                    <div class="sloth-score-box">
                        <span class="sloth-score-num" style="font-size:1.35rem; color:#6B7280;">—</span>
                        <span class="sloth-score-denom">Detay Bekliyor</span>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    f"""
                    <div class="sloth-score-box">
                        <span class="sloth-score-num">{score}</span>
                        <span class="sloth-score-denom">/ 100</span>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )

            if status in ("NEW", "UNSCORED", "PENDING_DETAIL"):
                b1, b2 = st.columns(2, gap="small")
                with b1:
                    if st.button("Reddet", key=f"rej_{job_id}", type="secondary", use_container_width=True):
                        st.session_state["rejecting_id"] = job_id
                with b2:
                    if st.button("Başvuruldu", key=f"app_{job_id}", type="primary", use_container_width=True):
                        db.mark_as_applied(job_id)
                        st.session_state.pop("rejecting_id", None)
                        sync_push_safe()
                        st.rerun()
            elif status == "APPLIED":
                outcome = job.get("application_outcome") or "ONGOING"
                if outcome == "COMPANY_REJECTED":
                    st.markdown('<span class="sloth-badge-neg">✕ Red Geldi</span>', unsafe_allow_html=True)
                else:
                    st.markdown('<span class="sloth-badge-pos">✓ Başvuruldu</span>', unsafe_allow_html=True)
            else:
                st.markdown(f'<span class="sloth-badge-neg">✕ {html.escape(status)}</span>', unsafe_allow_html=True)

        # Basvurulanlar sekmesine ozel kart alti aksiyonlar ve asama gecmisi
        if status == "APPLIED":
            outcome = job.get("application_outcome") or "ONGOING"
            stage_history = parse_stage_history(job.get("stage_history"))

            act_c1, act_c2, _ = st.columns([1.3, 1.5, 4.2], gap="small")
            with act_c1:
                rej_btn_label = "Reddi Geri Al" if outcome == "COMPANY_REJECTED" else "Red Geldi"
                if st.button(rej_btn_label, key=f"comp_rej_{job_id}", type="secondary", use_container_width=True):
                    db.toggle_company_rejected(job_id)
                    sync_push_safe()
                    st.rerun()
            with act_c2:
                if st.button("Aşama İlerlendi", key=f"stage_btn_{job_id}", type="primary", use_container_width=True):
                    if st.session_state.get("staging_id") == job_id:
                        st.session_state.pop("staging_id", None)
                    else:
                        st.session_state["staging_id"] = job_id

            if st.session_state.get("staging_id") == job_id:
                st_in, st_save, st_cancel = st.columns([4.2, 1.1, 1.0], gap="small")
                with st_in:
                    stage_note = st.text_input(
                        "Aşama Notu",
                        key=f"stage_note_{job_id}",
                        placeholder="Örn: İK ön görüşmesi yapıldı, teknik vaka gönderildi...",
                        label_visibility="collapsed",
                    )
                with st_save:
                    if st.button("Kaydet", key=f"stage_save_{job_id}", type="primary", use_container_width=True):
                        if stage_note.strip():
                            db.add_stage_note(job_id, stage_note)
                            st.session_state.pop("staging_id", None)
                            sync_push_safe()
                            st.rerun()
                        else:
                            st.warning("Lütfen bir aşama notu girin.")
                with st_cancel:
                    if st.button("İptal", key=f"stage_cancel_{job_id}", type="secondary", use_container_width=True):
                        st.session_state.pop("staging_id", None)
                        st.rerun()

            if stage_history:
                timeline_items = "".join(
                    f'<div style="font-size:0.84rem; color:#374151; margin:3px 0;">'
                    f'<span style="font-family:\'JetBrains Mono\',monospace; color:#4F46E5; font-weight:600;">'
                    f'{html.escape(str(item.get("date", "")))}</span> • {html.escape(str(item.get("note", "")))}</div>'
                    for item in stage_history
                )
                st.markdown(
                    f'<div style="background:#F9FAFB; border:1px solid #E5E7EB; border-radius:10px; '
                    f'padding:10px 14px; margin:8px 0 4px 0;">'
                    f'<div style="font-size:0.78rem; font-weight:700; color:#6B7280; margin-bottom:4px;">SÜREÇ AŞAMALARI</div>'
                    f'{timeline_items}</div>',
                    unsafe_allow_html=True,
                )

        # Inline rejection reason selector
        if st.session_state.get("rejecting_id") == job_id:
            st.divider()
            r_col1, r_col2 = st.columns([1.4, 2.0])
            with r_col1:
                preset = st.selectbox("Ret Sebebi", REJECT_PRESETS, key=f"preset_{job_id}")
            with r_col2:
                custom_note = st.text_input("Ek Not (Opsiyonel)", key=f"note_{job_id}", placeholder="Kısa açıklama...")

            c1, c2, _ = st.columns([1, 1, 3])
            with c1:
                if st.button("Ret Onayla", key=f"confirm_rej_{job_id}", type="primary", use_container_width=True):
                    full_reason = f"{preset}: {custom_note.strip()}" if custom_note.strip() else preset
                    db.mark_as_rejected(job_id, full_reason)
                    st.session_state.pop("rejecting_id", None)
                    sync_push_safe()
                    st.rerun()
            with c2:
                if st.button("İptal", key=f"cancel_rej_{job_id}", type="secondary", use_container_width=True):
                    st.session_state.pop("rejecting_id", None)
                    st.rerun()

        with st.expander("AI Değerlendirme Gerekçesi ve İlan Detayı"):
            st.markdown(f"**AI Gerekçesi:** {job.get('match_reason') or 'Henüz puanlanmadı.'}")
            if job.get("rejection_reason"):
                st.markdown(f"**Ret Gerekçesi:** {job['rejection_reason']}")
            full_desc = (job.get("description") or "").strip()
            short_desc = (job.get("short_description") or "").strip()
            if full_desc:
                st.markdown("**İlan Açıklaması:**")
                st.text(full_desc)
            elif short_desc:
                st.markdown("**Kısa Özet:**")
                st.write(short_desc)
            else:
                st.caption("İlan detay metni mevcut değil.")


def main() -> None:
    _bootstrap_secrets_to_env()
    inject_sloth_ui_css()
    render_login_gate()
    sync_pull_safe(force=False)

    db = DBManager(DB_PATH)
    metrics = db.get_dashboard_metrics()

    # Top Search & Pill Filter Bar
    with st.container(border=True):
        s_col, sync_col = st.columns([5.5, 1.3], gap="small")
        with s_col:
            search_query = st.text_input(
                "Arama",
                placeholder="Pozisyon, şirket veya konum ara (örn. Amazon, BI, Hibrit)...",
                label_visibility="collapsed",
            )
        with sync_col:
            if st.button("Drive Sync", type="secondary", use_container_width=True):
                sync_pull_safe(force=True)
                st.rerun()

        f1, f2, f3 = st.columns([2.2, 2.2, 1.8], gap="small")
        with f1:
            status_label = st.segmented_control(
                "Durum",
                options=["Yeni İlanlar", "Başvurulanlar", "Başvurulmayan", "Detay Bekleyen"],
                default="Yeni İlanlar",
                label_visibility="collapsed",
            )
        with f2:
            score_label = st.segmented_control(
                "Minimum Puan",
                options=["45+ Önerilen", "70+ Yüksek Uyum", "0+ Tümü (Boykot Dahil)"],
                default="45+ Önerilen",
                label_visibility="collapsed",
            )
        with f3:
            source_label = st.segmented_control(
                "Kaynak",
                options=["Tümü", "LinkedIn", "Kariyer.net", "Youthall"],
                default="Tümü",
                label_visibility="collapsed",
            )

        selected_outcomes: list[str] | None = None
        if status_label == "Başvurulanlar":
            oc1, oc2, _ = st.columns([1.4, 1.4, 4.2], gap="small")
            with oc1:
                show_ongoing = st.checkbox("Devam Edenler", value=True, key="filter_ongoing")
            with oc2:
                show_company_rejected = st.checkbox("Reddedilenler", value=True, key="filter_company_rejected")
            selected_outcomes = []
            if show_ongoing:
                selected_outcomes.append("ONGOING")
            if show_company_rejected:
                selected_outcomes.append("COMPANY_REJECTED")

    status_map = {
        "Yeni İlanlar": "NEW",
        "Başvurulanlar": "APPLIED",
        "Başvurulmayan": "REJECTED",
        "Detay Bekleyen": "PENDING_DETAIL",
    }
    score_map = {
        "45+ Önerilen": 45,
        "70+ Yüksek Uyum": 70,
        "0+ Tümü (Boykot Dahil)": 0,
    }

    selected_status = status_map.get(status_label or "Yeni İlanlar", "NEW")
    selected_min_score = score_map.get(score_label or "45+ Önerilen", 45)
    if selected_status in ("APPLIED", "REJECTED", "PENDING_DETAIL"):
        selected_min_score = 0
    selected_source = source_label or "Tümü"

    jobs = db.get_jobs_filtered(
        status=selected_status,
        min_score=selected_min_score,
        source=selected_source,
        search_query=search_query,
        outcomes=selected_outcomes,
    )

    # Result counter & inline metrics
    pending_metric = (
        f" • Detay Bekleyen: {metrics['pending_detail_count']}"
        if metrics.get("pending_detail_count", 0) > 0
        else ""
    )
    st.markdown(
        f"""
        <div class="sloth-header-row">
            <div class="sloth-result-counter">İstanbul Staj İlanları • {len(jobs)} Sonuç</div>
            <div class="sloth-metrics-inline">
                Yeni: {metrics['new_count']} • 70+ Uyum: {metrics['high_match_count']} • Başvurulan: {metrics['applied_count']} • Başvurulmayan: {metrics['unapplied_count']} • Reddedilen: {metrics['company_rejected_count']}{pending_metric}
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    notice = st.session_state.pop("sync_notice", None)
    if notice:
        level, msg = notice
        if level == "success":
            st.toast(msg)
        else:
            st.warning(msg)

    if not jobs:
        with st.container(border=True):
            st.info("Seçili filtrelere uygun ilan bulunamadı.")
        return

    for job in jobs:
        render_job_card(db, job)


if __name__ == "__main__":
    main()
