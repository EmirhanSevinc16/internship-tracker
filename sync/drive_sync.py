"""
Google Drive synchronization module (`sync/drive_sync.py`).
Supports Service Account authentication via `GOOGLE_SERVICE_ACCOUNT_JSON` env var
(for GitHub Actions Secrets) or local `internship-tracker-516116-2590557ee165.json`.
Provides `pull_db()`, `push_db()`, and `get_remote_db_info()` against the shared
`Internship_Tracker_DB` folder in Google Drive.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

SCOPES = ["https://www.googleapis.com/auth/drive"]
DEFAULT_CREDENTIALS_FILE = Path("internship-tracker-516116-2590557ee165.json")
DRIVE_FOLDER_NAME = "Internship_Tracker_DB"
REMOTE_DB_NAME = "internship_tracker.db"


def _get_drive_service():
    """Authenticate with Google Drive v3 API using env var or local JSON key."""
    env_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if env_json:
        info = json.loads(env_json)
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    elif DEFAULT_CREDENTIALS_FILE.exists():
        creds = Credentials.from_service_account_file(str(DEFAULT_CREDENTIALS_FILE), scopes=SCOPES)
    else:
        raise FileNotFoundError(
            "Google Drive kimlik bilgisi bulunamadi: GOOGLE_SERVICE_ACCOUNT_JSON env degiskeni "
            f"tanimli degil ve '{DEFAULT_CREDENTIALS_FILE}' mevcut degil."
        )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _find_folder_id(service: Any, folder_name: str = DRIVE_FOLDER_NAME) -> str:
    """Locate the shared Google Drive folder ID by name."""
    query = (
        f"name = '{folder_name}' and "
        "mimeType = 'application/vnd.google-apps.folder' and "
        "trashed = false"
    )
    resp = (
        service.files()
        .list(
            q=query,
            spaces="drive",
            fields="files(id, name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    files = resp.get("files", [])
    if not files:
        raise FileNotFoundError(
            f"Google Drive'da '{folder_name}' klasoru bulunamadi. "
            "Klasorun Service Account e-postasi ile paylasildigindan emin olun."
        )
    return files[0]["id"]


def _find_remote_db_file(service: Any, folder_id: str, filename: str = REMOTE_DB_NAME) -> dict[str, Any] | None:
    """Find the remote SQLite DB file inside the target Drive folder."""
    query = f"name = '{filename}' and '{folder_id}' in parents and trashed = false"
    resp = (
        service.files()
        .list(
            q=query,
            spaces="drive",
            fields="files(id, name, size, modifiedTime)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    files = resp.get("files", [])
    return files[0] if files else None


def pull_db(local_db_path: str | Path = "data/internship_tracker.db") -> bool:
    """
    Download `internship_tracker.db` from Drive's `Internship_Tracker_DB` folder.
    Returns True if downloaded, False if remote file does not exist yet (first run).
    """
    local_path = Path(local_db_path)
    local_path.parent.mkdir(parents=True, exist_ok=True)

    service = _get_drive_service()
    folder_id = _find_folder_id(service)
    remote_file = _find_remote_db_file(service, folder_id, local_path.name)

    if remote_file is None:
        print(f"[DRIVE PULL] Uzak klasorde '{local_path.name}' henuz yok; lokalden sifirdan baslanacak.")
        return False

    request = service.files().get_media(fileId=remote_file["id"], supportsAllDrives=True)
    tmp_path = local_path.with_suffix(".db.tmp")
    with io.FileIO(tmp_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()

    # Remove stale WAL/SHM sidecars if replacing local DB from Drive
    for sidecar in (Path(f"{local_path}-wal"), Path(f"{local_path}-shm")):
        if sidecar.exists():
            sidecar.unlink()

    tmp_path.replace(local_path)
    size_kb = int(remote_file.get("size", 0)) / 1024
    print(f"[DRIVE PULL] '{local_path.name}' indirildi ({size_kb:.1f} KB, modified: {remote_file.get('modifiedTime')}).")
    return True


def _checkpoint_wal(local_path: Path) -> None:
    """Flush SQLite WAL journal into the main .db file before uploading."""
    conn = sqlite3.connect(local_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.commit()
    finally:
        conn.close()


def push_db(local_db_path: str | Path = "data/internship_tracker.db") -> dict[str, Any]:
    """
    Checkpoint SQLite WAL and upload/update `internship_tracker.db` in Drive's
    `Internship_Tracker_DB` folder. Returns uploaded Drive file metadata.
    """
    local_path = Path(local_db_path)
    if not local_path.exists():
        raise FileNotFoundError(f"Yuklenecek lokal veritabani bulunamadi: {local_path}")

    _checkpoint_wal(local_path)

    service = _get_drive_service()
    folder_id = _find_folder_id(service)
    remote_file = _find_remote_db_file(service, folder_id, local_path.name)

    media = MediaFileUpload(str(local_path), mimetype="application/x-sqlite3", resumable=True)
    fields = "id, name, size, modifiedTime"

    if remote_file is not None:
        updated = (
            service.files()
            .update(
                fileId=remote_file["id"],
                media_body=media,
                fields=fields,
                supportsAllDrives=True,
            )
            .execute()
        )
        print(f"[DRIVE PUSH] '{updated['name']}' guncellendi (ID: {updated['id']}).")
        return updated

    metadata = {"name": local_path.name, "parents": [folder_id]}
    created = (
        service.files()
        .create(
            body=metadata,
            media_body=media,
            fields=fields,
            supportsAllDrives=True,
        )
        .execute()
    )
    print(f"[DRIVE PUSH] '{created['name']}' ilk kez yuklendi (ID: {created['id']}).")
    return created


def get_remote_db_info(filename: str = REMOTE_DB_NAME) -> dict[str, Any] | None:
    """Query Drive API for remote DB metadata (name, size, modifiedTime)."""
    service = _get_drive_service()
    folder_id = _find_folder_id(service)
    return _find_remote_db_file(service, folder_id, filename)
