"""
Turkish-aware text normalization, company/title canonicalization,
dedup_key hashing, and standard field mappers for job postings.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime

LEGAL_SUFFIX_PATTERNS = [
    r"\bsan\.?\s*ve\s*tic\.?\b",
    r"\bsanayi\s+ve\s+ticaret\b",
    r"\banonim\s+şirketi\b",
    r"\blimited\s+şirketi\b",
    r"\ba\.?\s*ş\.?\b",
    r"\bltd\.?\s*şti\.?\b",
    r"\bltd\.?\b",
    r"\bşti\.?\b",
    r"\binc\.?\b",
    r"\bcorp\.?\b",
    r"\bllc\b",
    r"\bgmbh\b",
    r"\btürkiye\b",
    r"\btopluluğu\b",
]
_LEGAL_RE = re.compile("|".join(LEGAL_SUFFIX_PATTERNS), flags=re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
_MULTI_SPACE_RE = re.compile(r"\s+")


def tr_lower(text: str | None) -> str:
    """Lowercase text safely for Turkish characters (avoids İ -> i\\u0307 bug)."""
    if not text:
        return ""
    return str(text).replace("İ", "i").replace("I", "ı").lower()


def clean_whitespace(text: str | None) -> str:
    """Collapse consecutive whitespace and strip ends."""
    if not text:
        return ""
    return _MULTI_SPACE_RE.sub(" ", str(text)).strip()


def normalize_company(company: str | None) -> str:
    """Normalize company name by lowercasing (Turkish-safe) and stripping legal suffixes."""
    text = tr_lower(company)
    text = _LEGAL_RE.sub(" ", text)
    text = _NON_ALNUM_RE.sub(" ", text)
    return clean_whitespace(text)


def normalize_title(title: str | None) -> str:
    """Normalize job title for canonical hashing and fuzzy comparison."""
    text = tr_lower(title)
    text = text.replace("–", " ").replace("—", " ").replace("-", " ")
    text = _NON_ALNUM_RE.sub(" ", text)
    return clean_whitespace(text)


def make_dedup_key(norm_company: str, norm_title: str) -> str:
    """Compute SHA-256 canonical deduplication key from normalized company and title."""
    payload = f"{norm_company}|{norm_title}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def standardize_work_model(raw_work_model: str | None, raw_location: str | None = None, is_remote: bool | None = None) -> str:
    """Map heterogeneous work model / location / is_remote inputs to On-site | Hybrid | Remote | Unknown."""
    if is_remote is True:
        return "Remote"

    combined = f"{tr_lower(raw_work_model)} {tr_lower(raw_location)}"
    if any(tok in combined for tok in ("uzaktan", "remote", "evden")):
        return "Remote"
    if any(tok in combined for tok in ("hibrit", "hybrid")):
        return "Hybrid"
    if any(tok in combined for tok in ("iş yerinde", "ofis", "on-site", "onsite")):
        return "On-site"
    if is_remote is False:
        return "On-site"
    return "Unknown"


def standardize_employment_type(raw_type: str | None) -> str:
    """Map employment type strings to Intern | Part-time | Full-time | Freelance | Unknown."""
    val = tr_lower(raw_type)
    if not val:
        return "Unknown"
    if any(tok in val for tok in ("staj", "intern", "trainee")):
        return "Intern"
    if any(tok in val for tok in ("yarı", "part-time", "part time")):
        return "Part-time"
    if any(tok in val for tok in ("tam", "full-time", "full time")):
        return "Full-time"
    if any(tok in val for tok in ("serbest", "freelance")):
        return "Freelance"
    return "Unknown"


def standardize_date(raw_date: str | None) -> str | None:
    """Parse DD.MM.YYYY or ISO-8601 date strings into YYYY-MM-DD, or return None."""
    if not raw_date:
        return None
    text = str(raw_date).strip()
    if not text or text.lower() in ("none", "null", "nan"):
        return None

    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:26], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue

    # Fallback: ISO date prefix YYYY-MM-DD
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", text)
    if match:
        return match.group(1)
    return None
