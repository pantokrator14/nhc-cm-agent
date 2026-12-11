"""Google Drive integration for hierarchical YYYY/MM folders and local state tracking."""

from __future__ import annotations

import calendar
import hashlib
import html as html_lib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Literal, NamedTuple

import google_auth_httplib2
import httplib2
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import credentials as oauth2_credentials
from google.oauth2 import service_account
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaInMemoryUpload, MediaIoBaseDownload

from config import DEFAULT_CREDENTIALS_REL, DEFAULT_STATE_PATH, resolve_project_path, resolve_timezone

logger = logging.getLogger(__name__)

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
DOCS_SCOPES = [
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/drive",
]
SPANISH_WEEKDAYS = (
    "Lunes",
    "Martes",
    "Miércoles",
    "Jueves",
    "Viernes",
    "Sábado",
    "Domingo",
)
SUPPORTED_MIME_TYPES = {
    "video/mp4",
    "image/jpeg",
    "image/png",
}
SUPPORTED_EXTENSIONS = {".mp4", ".jpg", ".jpeg", ".png"}
GOOGLE_FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
GOOGLE_DOC_MIME_TYPE = "application/vnd.google-apps.document"
PUBLICATIONS_FOLDER_NAME = "Publicaciones"
RAW_VIDEOS_FOLDER_NAME = "Videos crudos"
STATISTICS_FOLDER_NAME = "Estadísticas"
_PUBLICATIONS_FOLDER_NAMES = {"publicaciones", "publicaciones finales"}
_IGNORED_MONTH_SUBFOLDERS = {
    "estadistica",
    "estadisticas",
    "videos crudos",
    "video crudo",
    "publicaciones",
    "publicaciones finales",
}
FINAL_SKIP_STATUSES = {
    "APPROVED",
    "PUBLISHED",
    "DISCARDED",
    "ALREADY_IN_GUIDELINES",
}

_STATE_LOCK = threading.Lock()


class DriveServiceError(RuntimeError):
    """Raised when a Google Drive API or state operation fails."""


class DriveStorageQuotaError(DriveServiceError):
    """Raised when a Service Account lacks Drive storage quota to create a new file."""


class DriveOAuthExpiredError(DriveServiceError):
    """Raised when Google OAuth user credentials expired or were revoked (e.g. 7-day Testing mode)."""


@dataclass(frozen=True, slots=True)
class GoogleOAuthStatus:
    """Health status for Google OAuth 2.0 user credentials (`oauth_token.json`)."""

    enabled: bool
    is_valid: bool
    age_days: float | None = None
    days_until_7d_expiry: int | None = None
    needs_renewal: bool = False
    token_path: str = ""
    message: str = ""


class TempPublicLink(NamedTuple):
    """Temporary public download link and its Drive permission identifier."""

    url: str
    permission_id: str


class MonthFolderResolution(NamedTuple):
    """Resolved monthly Drive folder ID and whether it was newly created."""

    folder_id: str | None
    created: bool


def _get_state_path(state_path: Path | str | None = None) -> Path:
    if state_path is not None:
        return resolve_project_path(state_path)
    return DEFAULT_STATE_PATH


def _resolve_credentials_path(credentials_path: Path | str | None = None) -> Path:
    if credentials_path is None:
        oauth_env = os.getenv("GOOGLE_OAUTH_CREDENTIALS", "").strip()
        if oauth_env:
            oauth_path = resolve_project_path(oauth_env)
            if not oauth_path.is_file():
                raise DriveServiceError(
                    f"Archivo OAuth de Google no encontrado: {oauth_path}"
                )
            return oauth_path

    raw_creds = (
        str(credentials_path)
        if credentials_path is not None
        else os.getenv("GOOGLE_APPLICATION_CREDENTIALS", DEFAULT_CREDENTIALS_REL).strip()
        or DEFAULT_CREDENTIALS_REL
    )
    creds_path = resolve_project_path(raw_creds)
    if not creds_path.is_file():
        raise DriveServiceError(f"Archivo de credenciales no encontrado: {creds_path}")
    return creds_path


def _get_service_account_email(creds_path: Path) -> str:
    try:
        data = json.loads(creds_path.read_text(encoding="utf-8"))
        return str(data.get("client_email", "")).strip()
    except (OSError, json.JSONDecodeError):
        return ""


def _is_authorized_user_json(path: Path) -> bool:
    try:
        raw_data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(raw_data, dict) and (
        raw_data.get("type") == "authorized_user"
        or (
            "refresh_token" in raw_data
            and "client_id" in raw_data
            and "client_secret" in raw_data
            and raw_data.get("type") != "service_account"
        )
    )


def _load_google_credentials(
    scopes: list[str],
    credentials_path: Path | str | None = None,
) -> Any:
    """Load Service Account (with optional Workspace impersonation) or User OAuth2 credentials."""
    creds_path = _resolve_credentials_path(credentials_path)
    if _is_authorized_user_json(creds_path):
        return oauth2_credentials.Credentials.from_authorized_user_file(
            str(creds_path),
            scopes=scopes,
        )

    oauth_env = os.getenv("GOOGLE_OAUTH_CREDENTIALS", "").strip()
    if oauth_env:
        oauth_path = resolve_project_path(oauth_env)
        if not oauth_path.is_file():
            raise DriveServiceError(
                f"Archivo OAuth de Google no encontrado: {oauth_path}"
            )
        return oauth2_credentials.Credentials.from_authorized_user_file(
            str(oauth_path),
            scopes=scopes,
        )

    impersonate_email = os.getenv("GOOGLE_DRIVE_IMPERSONATE_EMAIL", "").strip()
    if impersonate_email:
        return service_account.Credentials.from_service_account_file(
            str(creds_path),
            scopes=scopes,
            subject=impersonate_email,
        )
    return service_account.Credentials.from_service_account_file(
        str(creds_path),
        scopes=scopes,
    )


def _is_storage_quota_error(exc: HttpError) -> bool:
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status != 403:
        return False
    raw_content = getattr(exc, "content", b"") or b""
    content_text = (
        raw_content.decode("utf-8", errors="ignore")
        if isinstance(raw_content, (bytes, bytearray))
        else str(raw_content)
    )
    combined = f"{exc} {content_text}".lower()
    return (
        "storagequotaexceeded" in combined
        or "service accounts do not have storage quota" in combined
    )


def _format_storage_quota_message(
    doc_title: str,
    folder_id: str,
    sa_email: str,
) -> str:
    sa_label = sa_email or "la Service Account"
    return (
        f"No se pudo crear el documento '{doc_title}' en Google Drive (carpeta {folder_id}) "
        f"porque {sa_label} no tiene cuota de almacenamiento propia (HTTP 403 storageQuotaExceeded).\n\n"
        "Soluciones permanentes (elige una):\n"
        "1) Mover la carpeta raíz a una Unidad Compartida (Shared Drive) y dar rol Gestor de contenido a la Service Account.\n"
        "2) Activar Domain-Wide Delegation en Google Workspace y configurar GOOGLE_DRIVE_IMPERSONATE_EMAIL (ej. ceo@nelhealthcoach.com).\n"
        "3) Configurar credenciales OAuth 2.0 de usuario en GOOGLE_OAUTH_CREDENTIALS.\n\n"
        f"Solución rápida para esta carpeta: crea manualmente un Google Doc vacío llamado '{doc_title}' "
        f"dentro de la carpeta {folder_id} y vuelve a ejecutar el comando para que el agente lo rellene."
    )


DRIVE_HTTP_TIMEOUT_SECONDS = 60


def _get_drive_client(credentials_path: Path | str | None = None) -> Resource:
    credentials = _load_google_credentials(DRIVE_SCOPES, credentials_path)
    authorized_http = google_auth_httplib2.AuthorizedHttp(
        credentials,
        http=httplib2.Http(timeout=DRIVE_HTTP_TIMEOUT_SECONDS),
    )
    return build("drive", "v3", http=authorized_http, cache_discovery=False)


def _get_docs_client(credentials_path: Path | str | None = None) -> Resource:
    credentials = _load_google_credentials(DOCS_SCOPES, credentials_path)
    authorized_http = google_auth_httplib2.AuthorizedHttp(
        credentials,
        http=httplib2.Http(timeout=DRIVE_HTTP_TIMEOUT_SECONDS),
    )
    return build("docs", "v1", http=authorized_http, cache_discovery=False)


def check_google_oauth_token_health(
    credentials_path: Path | str | None = None,
    oauth_credentials_path: Path | str | None = None,
    warn_age_days: float = 5.0,
) -> GoogleOAuthStatus:
    """Validate Google OAuth `authorized_user` token and report age for 7-day Testing renewal alerts."""
    target_path: Path | None = None
    if oauth_credentials_path:
        p = resolve_project_path(oauth_credentials_path)
        if p.is_file():
            target_path = p
    if target_path is None:
        oauth_env = os.getenv("GOOGLE_OAUTH_CREDENTIALS", "").strip()
        if oauth_env:
            p = resolve_project_path(oauth_env)
            if p.is_file():
                target_path = p
            else:
                return GoogleOAuthStatus(
                    enabled=True,
                    is_valid=False,
                    needs_renewal=True,
                    token_path=str(p),
                    message=f"Archivo GOOGLE_OAUTH_CREDENTIALS no encontrado: {p}",
                )
    if target_path is None and credentials_path is not None:
        p = resolve_project_path(credentials_path)
        if p.is_file() and _is_authorized_user_json(p):
            target_path = p

    if target_path is None:
        return GoogleOAuthStatus(
            enabled=False,
            is_valid=True,
            message="Usando Service Account (sin OAuth de usuario).",
        )

    if not _is_authorized_user_json(target_path):
        return GoogleOAuthStatus(
            enabled=True,
            is_valid=False,
            needs_renewal=True,
            token_path=str(target_path),
            message=f"El archivo '{target_path}' no tiene formato válido authorized_user.",
        )

    age_days: float | None = None
    days_until_7d: int | None = None
    try:
        raw = json.loads(target_path.read_text(encoding="utf-8"))
        created_raw = str(raw.get("created_at", "")).strip()
        if created_raw:
            created_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
        else:
            created_dt = datetime.fromtimestamp(target_path.stat().st_mtime, tz=timezone.utc)
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (datetime.now(timezone.utc) - created_dt).total_seconds() / 86400.0)
        days_until_7d = max(0, int(7 - age_days))
    except Exception:
        pass

    try:
        creds = oauth2_credentials.Credentials.from_authorized_user_file(
            str(target_path),
            scopes=DOCS_SCOPES,
        )
        creds.refresh(GoogleAuthRequest())
    except RefreshError as exc:
        return GoogleOAuthStatus(
            enabled=True,
            is_valid=False,
            age_days=age_days,
            days_until_7d_expiry=0,
            needs_renewal=True,
            token_path=str(target_path),
            message=f"Token OAuth expirado o revocado ({exc}).",
        )
    except Exception as exc:
        return GoogleOAuthStatus(
            enabled=True,
            is_valid=True,
            age_days=age_days,
            days_until_7d_expiry=days_until_7d,
            needs_renewal=bool(age_days is not None and age_days >= warn_age_days),
            token_path=str(target_path),
            message=f"No se pudo verificar refresh en vivo ({exc}).",
        )

    needs_renewal = bool(age_days is not None and age_days >= warn_age_days)
    return GoogleOAuthStatus(
        enabled=True,
        is_valid=True,
        age_days=age_days,
        days_until_7d_expiry=days_until_7d,
        needs_renewal=needs_renewal,
        token_path=str(target_path),
        message="Token OAuth de Google activo y válido.",
    )


def _execute_with_retry(
    request: Any,
    action_name: str,
    max_attempts: int = 3,
) -> Any:
    """Execute a Google API request with retries on transient socket timeouts."""
    for attempt in range(1, max_attempts + 1):
        try:
            return request.execute(num_retries=2)
        except RefreshError as exc:
            raise DriveOAuthExpiredError(
                f"El token OAuth de Google Drive expiró o fue revocado en '{action_name}': {exc}. "
                "Renuévalo con: .venv/bin/python scripts/google_oauth_setup.py"
            ) from exc
        except (TimeoutError, OSError, httplib2.HttpLib2Error) as exc:
            if attempt >= max_attempts:
                raise DriveServiceError(
                    f"Timeout/error de red tras {max_attempts} intentos en '{action_name}': {exc}"
                ) from exc
            wait_seconds = attempt * 2
            logger.warning(
                "Error de red transitorio en '%s' (intento %d/%d): %s. Reintentando en %ds...",
                action_name,
                attempt,
                max_attempts,
                exc,
                wait_seconds,
            )
            time.sleep(wait_seconds)


def _escape_drive_query_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _empty_state() -> dict[str, Any]:
    return {
        "files": {},
        "media_posts": {},
        "processed_comments": {},
        "published_guideline_headers": {},
        "tiktok_auth": {},
        "meta_auth": {},
        "location_state": {"next_index": 0, "cache": {}},
        "scheduled_sessions": {},
        "performance_memory": {},
        "dm_learning_memory": {"examples": []},
        "resource_files": {},
        "rollover_months": {},
        "guideline_snapshots": {},
        "manual_guideline_changes": [],
        "tiktok_weekly_snapshots": {},
        "admin_profiles": {},
    }


def _normalize_state_shape(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return _empty_state()
    return {
        "files": data["files"] if isinstance(data.get("files"), dict) else {},
        "media_posts": data["media_posts"] if isinstance(data.get("media_posts"), dict) else {},
        "processed_comments": (
            data["processed_comments"]
            if isinstance(data.get("processed_comments"), dict)
            else {}
        ),
        "published_guideline_headers": (
            data["published_guideline_headers"]
            if isinstance(data.get("published_guideline_headers"), dict)
            else {}
        ),
        "tiktok_auth": data["tiktok_auth"] if isinstance(data.get("tiktok_auth"), dict) else {},
        "meta_auth": data["meta_auth"] if isinstance(data.get("meta_auth"), dict) else {},
        "location_state": (
            data["location_state"]
            if isinstance(data.get("location_state"), dict)
            else {"next_index": 0, "cache": {}}
        ),
        "scheduled_sessions": (
            data["scheduled_sessions"]
            if isinstance(data.get("scheduled_sessions"), dict)
            else {}
        ),
        "performance_memory": (
            data["performance_memory"]
            if isinstance(data.get("performance_memory"), dict)
            else {}
        ),
        "dm_learning_memory": (
            data["dm_learning_memory"]
            if isinstance(data.get("dm_learning_memory"), dict)
            else {"examples": []}
        ),
        "resource_files": (
            data["resource_files"]
            if isinstance(data.get("resource_files"), dict)
            else {}
        ),
        "rollover_months": (
            data["rollover_months"]
            if isinstance(data.get("rollover_months"), dict)
            else {}
        ),
        "guideline_snapshots": (
            data["guideline_snapshots"]
            if isinstance(data.get("guideline_snapshots"), dict)
            else {}
        ),
        "manual_guideline_changes": (
            list(data["manual_guideline_changes"])
            if isinstance(data.get("manual_guideline_changes"), list)
            else []
        ),
        "tiktok_weekly_snapshots": (
            data["tiktok_weekly_snapshots"]
            if isinstance(data.get("tiktok_weekly_snapshots"), dict)
            else {}
        ),
        "admin_profiles": (
            data["admin_profiles"]
            if isinstance(data.get("admin_profiles"), dict)
            else {}
        ),
    }


def _read_state_unlocked(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DriveServiceError(f"No se pudo leer {path}: {exc}") from exc
    return _normalize_state_shape(data)


def _save_state_unlocked(state: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    tmp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp_path, path)


def load_state(state_path: Path | str | None = None) -> dict[str, Any]:
    """Load the local state registry (`files`, `media_posts`, `processed_comments`)."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        return _read_state_unlocked(path)


def get_scheduled_times_from_state(state_path: Path | str | None = None) -> list[str]:
    """Return ISO scheduled_time strings for APPROVED/PUBLISHED files in `state.json`."""
    state = load_state(state_path)
    slots: list[str] = []
    for entry in state["files"].values():
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status", "")).upper()
        scheduled = str(entry.get("scheduled_time", "")).strip()
        if status in {"APPROVED", "PUBLISHED"} and scheduled:
            slots.append(scheduled)
    return sorted(slots)


def mark_file_state(
    file_id: str,
    status: str,
    metadata: dict[str, Any] | None = None,
    state_path: Path | str | None = None,
) -> None:
    """Persist or update a Drive file's processing status in `state.json`."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()

        files = state["files"]
        entry = files.get(file_id, {})
        entry.update(
            {
                "status": status.upper(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        if metadata:
            entry.update(metadata)
        files[file_id] = entry
        _save_state_unlocked(state, path)


def _normalize_match_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", ascii_text.lower()).strip()


def mark_guideline_header_published(
    doc_header: str,
    month_folder_id: str = "",
    file_id: str = "",
    state_path: Path | str | None = None,
) -> None:
    """Record a guideline doc header as manually/already published in `state.json`."""
    key = _normalize_match_text(doc_header)
    if not key:
        return
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()

        state["published_guideline_headers"][key] = {
            "header": doc_header.strip(),
            "month_folder_id": month_folder_id,
            "file_id": file_id,
            "marked_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_state_unlocked(state, path)


def unmark_guideline_header_published(
    doc_header: str,
    state_path: Path | str | None = None,
) -> bool:
    """Remove a guideline header from `published_guideline_headers` so it can be republished."""
    key = _normalize_match_text(_strip_published_marker(doc_header))
    if not key:
        return False
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            return False
        pub_map = state.get("published_guideline_headers", {})
        removed = False
        for k in list(pub_map.keys()):
            if _normalize_match_text(_strip_published_marker(k)) == key:
                pub_map.pop(k, None)
                removed = True
        if removed:
            _save_state_unlocked(state, path)
        return removed


def get_tiktok_auth_state(state_path: Path | str | None = None) -> dict[str, Any]:
    """Return persisted TikTok OAuth tokens (`access_token`, `refresh_token`, `expires_at`)."""
    state = load_state(state_path)
    auth = state.get("tiktok_auth")
    return dict(auth) if isinstance(auth, dict) else {}


def save_tiktok_auth_state(
    auth_data: dict[str, Any],
    state_path: Path | str | None = None,
) -> None:
    """Persist refreshed TikTok OAuth tokens in `state.json`."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        state["tiktok_auth"] = dict(auth_data)
        _save_state_unlocked(state, path)


def _token_fingerprint(token: str) -> str:
    """Return a short non-reversible SHA-256 fingerprint for comparing `.env` tokens."""
    cleaned = token.strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def get_meta_auth_state(state_path: Path | str | None = None) -> dict[str, Any]:
    """Return persisted Meta access token metadata (`access_token`, `expires_at`, `checked_at`)."""
    state = load_state(state_path)
    auth = state.get("meta_auth")
    return dict(auth) if isinstance(auth, dict) else {}


def clear_meta_auth_state(state_path: Path | str | None = None) -> None:
    """Clear persisted Meta access token metadata from `state.json` (e.g. when revoked)."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        if state.get("meta_auth"):
            state["meta_auth"] = {}
            _save_state_unlocked(state, path)


def save_meta_auth_state(
    auth_data: dict[str, Any],
    state_path: Path | str | None = None,
) -> None:
    """Persist refreshed or inspected Meta access token metadata in `state.json`."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        existing = state.get("meta_auth")
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(auth_data)
        state["meta_auth"] = merged
        _save_state_unlocked(state, path)


def get_effective_meta_token(
    env_token: str,
    state_path: Path | str | None = None,
) -> str:
    """Return the freshest valid Meta access token (persisted in state or fallback to `.env`)."""
    env_clean = env_token.strip()
    meta_auth = get_meta_auth_state(state_path)
    persisted = str(meta_auth.get("access_token", "")).strip()
    source_fp = str(meta_auth.get("source_env_fp", "")).strip()
    expires_at = int(meta_auth.get("expires_at") or 0)
    if source_fp and env_clean and source_fp != _token_fingerprint(env_clean):
        return env_clean
    if persisted and (expires_at == 0 or expires_at > time.time() + 60):
        return persisted
    return env_clean


def get_admin_profiles(state_path: Path | str | None = None) -> dict[str, dict[str, str]]:
    """Return cached Telegram admin identity profiles keyed by `str(chat_id)`."""
    state = load_state(state_path)
    raw = state.get("admin_profiles")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for key, val in raw.items():
        if isinstance(val, dict):
            result[str(key)] = {str(k): str(v) for k, v in val.items() if v is not None}
    return result


def save_admin_profile(
    chat_id: int,
    profile: dict[str, str],
    state_path: Path | str | None = None,
) -> None:
    """Persist a Telegram admin profile (`username`, `full_name`, etc.) if changed."""
    clean_profile = {
        str(k): str(v).strip()
        for k, v in profile.items()
        if v is not None and str(v).strip()
    }
    if not clean_profile:
        return
    key = str(chat_id)
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        profiles = state.setdefault("admin_profiles", {})
        if not isinstance(profiles, dict):
            profiles = {}
            state["admin_profiles"] = profiles
        existing = profiles.get(key)
        if isinstance(existing, dict) and existing == clean_profile:
            return
        profiles[key] = clean_profile
        _save_state_unlocked(state, path)


LOCATION_ROTATION_OPTIONS: tuple[str, ...] = ("California",)


def get_next_location_label(
    *,
    advance: bool = False,
    state_path: Path | str | None = None,
) -> str:
    """Return the configured Instagram location label (fixed to 'California')."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        loc_state = state.get("location_state")
        if not isinstance(loc_state, dict):
            loc_state = {"next_index": 0, "cache": {}}
        idx = int(loc_state.get("next_index") or 0) % len(LOCATION_ROTATION_OPTIONS)
        label = LOCATION_ROTATION_OPTIONS[idx]
        if advance:
            loc_state["next_index"] = (idx + 1) % len(LOCATION_ROTATION_OPTIONS)
            if not isinstance(loc_state.get("cache"), dict):
                loc_state["cache"] = {}
            state["location_state"] = loc_state
            _save_state_unlocked(state, path)
        return label


def get_cached_location_id(
    label: str,
    state_path: Path | str | None = None,
) -> str:
    """Read cached Facebook Page location_id for `label` from `state.json`."""
    state = load_state(state_path)
    loc_state = state.get("location_state") or {}
    cache = loc_state.get("cache") if isinstance(loc_state, dict) else {}
    if not isinstance(cache, dict):
        return ""
    return str(cache.get(label, "")).strip()


def save_cached_location_id(
    label: str,
    location_id: str,
    state_path: Path | str | None = None,
) -> None:
    """Cache resolved Facebook Page `location_id` for `label` in `state.json`."""
    if not label.strip() or not location_id.strip():
        return
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        loc_state = state.get("location_state")
        if not isinstance(loc_state, dict):
            loc_state = {"next_index": 0, "cache": {}}
        cache = loc_state.get("cache")
        if not isinstance(cache, dict):
            cache = {}
        cache[label.strip()] = location_id.strip()
        loc_state["cache"] = cache
        loc_state.setdefault("next_index", 0)
        state["location_state"] = loc_state
        _save_state_unlocked(state, path)


def save_scheduled_session(
    proposal_id: str,
    session_data: dict[str, Any],
    state_path: Path | str | None = None,
) -> None:
    """Persist an approved `ProposalSession` in `state.json` so it survives restarts."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        state["scheduled_sessions"][str(proposal_id)] = dict(session_data)
        _save_state_unlocked(state, path)


def remove_scheduled_session(
    proposal_id: str,
    state_path: Path | str | None = None,
) -> None:
    """Remove a completed/discarded `ProposalSession` from `state.json`."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            return
        if str(proposal_id) in state["scheduled_sessions"]:
            state["scheduled_sessions"].pop(str(proposal_id), None)
            _save_state_unlocked(state, path)


def load_scheduled_sessions(
    state_path: Path | str | None = None,
) -> dict[str, dict[str, Any]]:
    """Load persisted scheduled sessions for startup rehydration."""
    state = load_state(state_path)
    raw = state.get("scheduled_sessions", {})
    return {
        str(k): dict(v)
        for k, v in raw.items()
        if isinstance(v, dict)
    }


def get_performance_memory(state_path: Path | str | None = None) -> dict[str, Any]:
    """Return learned weekly performance insights stored in `state.json`."""
    state = load_state(state_path)
    mem = state.get("performance_memory")
    return dict(mem) if isinstance(mem, dict) else {}


def save_performance_memory(
    memory_data: dict[str, Any],
    state_path: Path | str | None = None,
) -> None:
    """Persist weekly performance insights in `state.json` to guide future Gemini proposals."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        existing = state.get("performance_memory")
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.update(memory_data)
        state["performance_memory"] = merged
        _save_state_unlocked(state, path)


def save_published_media(
    media_id: str,
    has_keyword_cta: bool,
    keyword: str,
    target_link: str,
    public_reply_text: str,
    file_id: str | None = None,
    state_path: Path | str | None = None,
    dm_message: str = "",
) -> None:
    """Persist published Instagram `media_id` and DM automation metadata in `state.json`."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()

        state["media_posts"][str(media_id)] = {
            "file_id": file_id or "",
            "has_keyword_cta": bool(has_keyword_cta),
            "keyword": keyword.strip().upper() if has_keyword_cta else "",
            "target_link": target_link.strip() if has_keyword_cta else "",
            "dm_message": dm_message.strip() if has_keyword_cta else "",
            "public_reply_text": public_reply_text.strip() if has_keyword_cta else "",
            "published_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_state_unlocked(state, path)


def get_dm_learning_memory(state_path: Path | str | None = None) -> dict[str, Any]:
    """Return stored admin DM edit examples and style preferences from `state.json`."""
    state = load_state(state_path)
    mem = state.get("dm_learning_memory")
    if isinstance(mem, dict):
        examples = mem.get("examples")
        return {
            "examples": list(examples) if isinstance(examples, list) else [],
        }
    return {"examples": []}


def record_dm_learning_example(
    *,
    proposal_id: str,
    updated_dm: str,
    previous_dm: str = "",
    feedback: str = "",
    keyword: str = "",
    post_title: str = "",
    target_link: str = "",
    public_reply_text: str = "",
    state_path: Path | str | None = None,
    max_examples: int = 12,
) -> bool:
    """Upsert an admin-edited DM example in `state.json` so future proposals match Manuel's tone."""
    clean_updated = updated_dm.strip()
    if not clean_updated:
        return False

    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()

        raw_mem = state.get("dm_learning_memory")
        examples_raw = raw_mem.get("examples") if isinstance(raw_mem, dict) else []
        examples: list[dict[str, Any]] = [
            dict(item) for item in (examples_raw or []) if isinstance(item, dict)
        ]

        existing_entry = next(
            (item for item in examples if str(item.get("proposal_id", "")) == str(proposal_id)),
            None,
        )
        initial_dm = (
            str(existing_entry.get("initial_dm", "")).strip()
            if existing_entry is not None
            else previous_dm.strip()
        )
        notes: list[str] = (
            [str(n) for n in existing_entry.get("feedback_notes", []) if str(n).strip()]
            if existing_entry is not None and isinstance(existing_entry.get("feedback_notes"), list)
            else []
        )
        clean_feedback = feedback.strip()
        if clean_feedback and clean_feedback not in notes:
            notes.append(clean_feedback)

        examples = [
            item for item in examples if str(item.get("proposal_id", "")) != str(proposal_id)
        ]
        examples.append(
            {
                "proposal_id": str(proposal_id),
                "post_title": post_title.strip(),
                "keyword": keyword.strip().upper(),
                "target_link": target_link.strip(),
                "initial_dm": initial_dm,
                "approved_dm": clean_updated,
                "public_reply_text": public_reply_text.strip(),
                "feedback_notes": notes[-5:],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        if len(examples) > max_examples:
            examples = examples[-max_examples:]

        state["dm_learning_memory"] = {"examples": examples}
        _save_state_unlocked(state, path)
    return True


def format_dm_learning_context(memory_data: dict[str, Any], limit: int = 6) -> str:
    """Format stored DM edit examples into a concise prompt block for Gemini."""
    examples = memory_data.get("examples")
    if not isinstance(examples, list) or not examples:
        return ""

    selected = [ex for ex in examples[-limit:] if isinstance(ex, dict) and ex.get("approved_dm")]
    if not selected:
        return ""

    lines: list[str] = [
        "Usa como referencia de estilo, tono, cercanía y estructura estos mensajes DM aprobados/editados por Manuel:"
    ]
    for idx, ex in enumerate(selected, start=1):
        title = str(ex.get("post_title", "")).strip() or "Publicación"
        kw = str(ex.get("keyword", "")).strip()
        approved_dm = str(ex.get("approved_dm", "")).strip()
        notes = ex.get("feedback_notes") or []
        header = f"{idx}. Post '{title}'" + (f" (Palabra clave: {kw})" if kw else "")
        lines.append(header)
        if notes:
            lines.append(f"   Preferencia indicada por Manuel: {'; '.join(str(n) for n in notes)}")
        lines.append(f"   DM preferido por Manuel:\n   {approved_dm}")
    return "\n".join(lines)


def get_published_media(
    media_id: str,
    state_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Retrieve stored automation metadata for a published Instagram `media_id`."""
    state = load_state(state_path)
    entry = state["media_posts"].get(str(media_id))
    return dict(entry) if isinstance(entry, dict) else None


def is_comment_processed(
    comment_id: str,
    state_path: Path | str | None = None,
) -> bool:
    """Return True if `comment_id` was already handled by the Instagram webhook."""
    state = load_state(state_path)
    return str(comment_id) in state["processed_comments"]


def mark_comment_processed(
    comment_id: str,
    media_id: str,
    username: str = "",
    dm_sent: bool = False,
    reply_sent: bool = False,
    state_path: Path | str | None = None,
) -> None:
    """Record a handled `comment_id` in `state.json` to prevent duplicate replies/DMs."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()

        state["processed_comments"][str(comment_id)] = {
            "media_id": str(media_id),
            "username": username,
            "dm_sent": dm_sent,
            "reply_sent": reply_sent,
            "processed_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_state_unlocked(state, path)


def get_guideline_month_snapshot(
    month_folder_id: str,
    state_path: Path | str | None = None,
) -> dict[str, dict[str, Any]] | None:
    """Return stored entry snapshots for `month_folder_id`, or None if never initialized."""
    state = load_state(state_path)
    snaps = state.get("guideline_snapshots", {})
    month_rec = snaps.get(str(month_folder_id))
    if not isinstance(month_rec, dict):
        return None
    entries = month_rec.get("entries")
    if not isinstance(entries, dict):
        return None
    return {str(k): dict(v) for k, v in entries.items() if isinstance(v, dict)}


def save_guideline_month_snapshot(
    month_folder_id: str,
    entries: list[GuidelineEntry],
    state_path: Path | str | None = None,
) -> None:
    """Persist normalized snapshots for all entries currently in the monthly `Pautas` doc."""
    path = _get_state_path(state_path)
    entries_map: dict[str, dict[str, Any]] = {}
    for entry in entries:
        snap = guideline_entry_snapshot(entry)
        entries_map[snap["header_key"]] = snap

    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        state["guideline_snapshots"][str(month_folder_id)] = {
            "entries": entries_map,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        _save_state_unlocked(state, path)


def upsert_guideline_entry_snapshot(
    month_folder_id: str,
    entry: GuidelineEntry,
    state_path: Path | str | None = None,
    *,
    baseline_entries: list[GuidelineEntry] | None = None,
) -> None:
    """Update one entry's snapshot after a bot-initiated Doc write (prevents false manual alerts)."""
    path = _get_state_path(state_path)
    snap = guideline_entry_snapshot(entry)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        snaps = state["guideline_snapshots"]
        month_key = str(month_folder_id)
        month_rec = snaps.get(month_key)
        if not isinstance(month_rec, dict) or not isinstance(month_rec.get("entries"), dict):
            base_map: dict[str, dict[str, Any]] = {}
            for base_entry in baseline_entries or []:
                b_snap = guideline_entry_snapshot(base_entry)
                base_map[b_snap["header_key"]] = b_snap
            month_rec = {"entries": base_map}
        month_rec["entries"][snap["header_key"]] = snap
        month_rec["updated_at"] = datetime.now(timezone.utc).isoformat()
        snaps[month_key] = month_rec
        _save_state_unlocked(state, path)


def mark_guideline_snapshot_published(
    month_folder_id: str,
    header: str,
    state_path: Path | str | None = None,
) -> None:
    """Mark an entry snapshot as `[PUBLICADO]` after the bot marks the Doc itself."""
    path = _get_state_path(state_path)
    h_key = _normalize_match_text(_strip_published_marker(header))
    if not month_folder_id or not h_key:
        return
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            return
        month_rec = state.get("guideline_snapshots", {}).get(str(month_folder_id))
        if not isinstance(month_rec, dict) or not isinstance(month_rec.get("entries"), dict):
            return
        snap = month_rec["entries"].get(h_key)
        if not isinstance(snap, dict):
            return
        snap = dict(snap)
        snap["is_marked_published"] = True
        if "[PUBLICADO]" not in str(snap.get("header", "")).upper():
            snap["header"] = f"{snap.get('header', header)} [PUBLICADO]".strip()
        snap["fingerprint"] = _compute_snapshot_fingerprint(snap)
        month_rec["entries"][h_key] = snap
        month_rec["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_state_unlocked(state, path)


def unmark_guideline_snapshot_published(
    month_folder_id: str,
    header: str,
    state_path: Path | str | None = None,
) -> None:
    """Clear `[PUBLICADO]` on an entry snapshot when reopening a post for republication."""
    path = _get_state_path(state_path)
    h_key = _normalize_match_text(_strip_published_marker(header))
    if not month_folder_id or not h_key:
        return
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            return
        month_rec = state.get("guideline_snapshots", {}).get(str(month_folder_id))
        if not isinstance(month_rec, dict) or not isinstance(month_rec.get("entries"), dict):
            return
        snap = month_rec["entries"].get(h_key)
        if not isinstance(snap, dict):
            return
        snap = dict(snap)
        snap["is_marked_published"] = False
        snap["header"] = _strip_published_marker(str(snap.get("header", header)))
        snap["fingerprint"] = _compute_snapshot_fingerprint(snap)
        month_rec["entries"][h_key] = snap
        month_rec["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_state_unlocked(state, path)


def record_manual_guideline_change(
    record: dict[str, Any],
    state_path: Path | str | None = None,
) -> None:
    """Persist a manual Doc edit record in `state.json` (most recent 40 entries)."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        history = list(state.get("manual_guideline_changes") or [])
        history.append(dict(record))
        state["manual_guideline_changes"] = history[-40:]
        _save_state_unlocked(state, path)


def get_recent_manual_guideline_changes(
    month_folder_id: str = "",
    limit: int = 8,
    state_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return recent manual changes detected in `Pautas`, optionally filtered by month."""
    state = load_state(state_path)
    items = [
        dict(r)
        for r in (state.get("manual_guideline_changes") or [])
        if isinstance(r, dict)
        and (not month_folder_id or str(r.get("month_folder_id", "")) == str(month_folder_id))
    ]
    return items[-max(1, limit) :]


def format_manual_guideline_changes_context(
    month_folder_id: str = "",
    limit: int = 6,
    state_path: Path | str | None = None,
) -> str:
    """Format recent manual edits in `Pautas` as context for subsequent proposals."""
    changes = get_recent_manual_guideline_changes(
        month_folder_id=month_folder_id,
        limit=limit,
        state_path=state_path,
    )
    if not changes:
        return ""
    lines = [
        "=== CAMBIOS MANUALES DETECTADOS EN EL DOCUMENTO PAUTAS ===",
        "Nota operativa: El equipo editó manualmente el documento Pautas en Google Docs; respeta estos cambios en las siguientes propuestas:",
    ]
    for item in changes:
        header = str(item.get("header", "Pauta"))
        ctype = str(item.get("change_type", "modified"))
        fields = ", ".join(str(f) for f in (item.get("changed_fields") or []))
        when = str(item.get("detected_at_local", item.get("detected_at", "")))
        fname = str(item.get("file_name", ""))
        file_note = f" (archivo: {fname})" if fname else ""
        if ctype == "added":
            lines.append(f"- [{when}] Agregada manualmente: {header}{file_note}")
        elif ctype == "removed":
            lines.append(f"- [{when}] Eliminada manualmente del Doc: {header}{file_note}")
        else:
            detail = f" — campos modificados: {fields}" if fields else ""
            lines.append(f"- [{when}] Modificada manualmente: {header}{file_note}{detail}")
    return "\n".join(lines)


def _is_supported_media(file_meta: dict[str, Any]) -> bool:
    mime_type = (file_meta.get("mimeType") or "").lower()
    name = (file_meta.get("name") or "").lower()
    ext = Path(name).suffix
    return mime_type in SUPPORTED_MIME_TYPES or ext in SUPPORTED_EXTENSIONS


def _find_subfolder_id(
    service: Resource,
    parent_id: str,
    folder_name: str,
) -> str | None:
    escaped_name = _escape_drive_query_value(folder_name)
    query = (
        f"'{parent_id}' in parents "
        f"and name = '{escaped_name}' "
        f"and mimeType = '{GOOGLE_FOLDER_MIME_TYPE}' "
        "and trashed = false"
    )
    response = _execute_with_retry(
        service.files().list(
            q=query,
            spaces="drive",
            corpora="allDrives",
            fields="files(id, name)",
            pageSize=5,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ),
        f"find_subfolder({folder_name})",
    )
    folders = response.get("files", [])
    if not folders:
        return None
    if len(folders) > 1:
        logger.warning(
            "Se encontraron %d subcarpetas llamadas '%s' dentro de %s; usando la primera (%s).",
            len(folders),
            folder_name,
            parent_id,
            folders[0]["id"],
        )
    return str(folders[0]["id"])


def _create_subfolder(
    service: Resource,
    parent_id: str,
    folder_name: str,
) -> str:
    created = _execute_with_retry(
        service.files().create(
            body={
                "name": folder_name,
                "mimeType": GOOGLE_FOLDER_MIME_TYPE,
                "parents": [parent_id],
            },
            fields="id, name",
            supportsAllDrives=True,
        ),
        f"create_subfolder({folder_name})",
    )
    folder_id = str(created["id"])
    logger.info(
        "Subcarpeta '%s' creada automáticamente en Google Drive (id=%s, parent=%s).",
        folder_name,
        folder_id,
        parent_id,
    )
    return folder_id


def ensure_current_month_folder(
    root_folder_id: str,
    year_str: str,
    month_str: str,
    credentials_path: Path | str | None = None,
    create_if_missing: bool = True,
) -> MonthFolderResolution:
    """Resolve `YYYY/MM` inside `NELHEALTHCOACH Publicaciones`, creating missing folders if enabled."""
    normalized_year = year_str.strip()
    normalized_month = (
        month_str.strip().zfill(2) if month_str.strip().isdigit() else month_str.strip()
    )

    try:
        creds_path = _resolve_credentials_path(credentials_path)
        service = _get_drive_client(creds_path)

        try:
            root_meta = _execute_with_retry(
                service.files().get(
                    fileId=root_folder_id,
                    fields="id, name, mimeType, trashed",
                    supportsAllDrives=True,
                ),
                f"get_root_folder({root_folder_id})",
            )
            if root_meta.get("trashed"):
                raise DriveServiceError(
                    f"La carpeta raíz DRIVE_ROOT_FOLDER_ID={root_folder_id} está en la papelera de Google Drive."
                )
        except HttpError as root_exc:
            if root_exc.resp.status in {403, 404}:
                sa_email = _get_service_account_email(creds_path)
                email_hint = f" con '{sa_email}'" if sa_email else " con la Service Account"
                raise DriveServiceError(
                    f"No se puede acceder a DRIVE_ROOT_FOLDER_ID={root_folder_id} "
                    f"(HTTP {root_exc.resp.status}). Verifica que el ID sea correcto y que "
                    f"la carpeta 'NELHEALTHCOACH Publicaciones' esté compartida{email_hint} "
                    "con permiso de Editor."
                ) from root_exc
            raise

        created_any = False
        year_folder_id = _find_subfolder_id(service, root_folder_id, normalized_year)
        if not year_folder_id:
            if not create_if_missing:
                logger.warning(
                    "No existe la carpeta del año '%s' dentro de root_folder_id=%s.",
                    normalized_year,
                    root_folder_id,
                )
                return MonthFolderResolution(folder_id=None, created=False)
            year_folder_id = _create_subfolder(service, root_folder_id, normalized_year)
            created_any = True

        month_folder_id = _find_subfolder_id(service, year_folder_id, normalized_month)
        if not month_folder_id:
            if not create_if_missing:
                logger.warning(
                    "No existe la carpeta del mes '%s' dentro de '%s' (year_folder_id=%s).",
                    normalized_month,
                    normalized_year,
                    year_folder_id,
                )
                return MonthFolderResolution(folder_id=None, created=False)
            month_folder_id = _create_subfolder(service, year_folder_id, normalized_month)
            created_any = True

        if create_if_missing:
            try:
                ensure_month_structure(month_folder_id, credentials_path=creds_path)
            except Exception as struct_exc:
                logger.debug(
                    "No se pudo completar subcarpetas mensuales en %s/%s: %s",
                    normalized_year,
                    normalized_month,
                    struct_exc,
                )

        logger.debug(
            "Carpeta mensual resuelta: %s/%s -> %s (created=%s)",
            normalized_year,
            normalized_month,
            month_folder_id,
            created_any,
        )
        return MonthFolderResolution(folder_id=month_folder_id, created=created_any)
    except HttpError as exc:
        raise DriveServiceError(
            f"Error de Google Drive resolviendo carpeta {normalized_year}/{normalized_month}: {exc}"
        ) from exc


def get_current_month_folder_id(
    root_folder_id: str,
    year_str: str,
    month_str: str,
    credentials_path: Path | str | None = None,
    create_if_missing: bool = True,
) -> str | None:
    """Resolve (and optionally create) the `YYYY/MM` subfolder ID inside `NELHEALTHCOACH Publicaciones`."""
    return ensure_current_month_folder(
        root_folder_id=root_folder_id,
        year_str=year_str,
        month_str=month_str,
        credentials_path=credentials_path,
        create_if_missing=create_if_missing,
    ).folder_id


def get_guidelines_text(
    doc_id: str,
    credentials_path: Path | str | None = None,
) -> str:
    """Export and return the plain-text content of a Google Doc by ID."""
    try:
        service = _get_drive_client(credentials_path)
        meta = _execute_with_retry(
            service.files().get(
                fileId=doc_id,
                fields="id, name, mimeType",
                supportsAllDrives=True,
            ),
            f"get_guidelines_meta({doc_id})",
        )
        mime_type = meta.get("mimeType", "")
        if mime_type == GOOGLE_DOC_MIME_TYPE:
            content_bytes: bytes = _execute_with_retry(
                service.files().export(fileId=doc_id, mimeType="text/plain"),
                f"export_guidelines({doc_id})",
            )
        else:
            content_bytes = _execute_with_retry(
                service.files().get_media(fileId=doc_id, supportsAllDrives=True),
                f"download_guidelines({doc_id})",
            )

        text = content_bytes.decode("utf-8-sig").strip()
        if not text:
            raise DriveServiceError(
                f"El documento de pautas '{meta.get('name', doc_id)}' está vacío."
            )
        logger.debug("Pautas leídas correctamente (%d caracteres).", len(text))
        return text
    except HttpError as exc:
        raise DriveServiceError(
            f"Error de Google Drive al leer el documento {doc_id}: {exc}"
        ) from exc


def get_monthly_guidelines(
    month_folder_id: str,
    credentials_path: Path | str | None = None,
) -> str:
    """Find the Google Doc inside `month_folder_id` (most recent if >1) and return its text."""
    try:
        service = _get_drive_client(credentials_path)
        query = (
            f"'{month_folder_id}' in parents "
            f"and mimeType = '{GOOGLE_DOC_MIME_TYPE}' "
            "and trashed = false"
        )
        response = _execute_with_retry(
            service.files().list(
                q=query,
                spaces="drive",
                corpora="allDrives",
                fields="files(id, name, modifiedTime)",
                orderBy="modifiedTime desc",
                pageSize=10,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ),
            f"list_monthly_guidelines({month_folder_id})",
        )
        docs = response.get("files", [])
        if not docs:
            raise DriveServiceError(
                f"No se encontró ningún Google Doc de pautas en la carpeta del mes ({month_folder_id})."
            )

        if len(docs) > 1:
            logger.warning(
                "Se encontraron %d Google Docs en la carpeta del mes %s; "
                "usando el modificado más recientemente: '%s' (%s).",
                len(docs),
                month_folder_id,
                docs[0].get("name"),
                docs[0]["id"],
            )

        doc_id = str(docs[0]["id"])
        doc_name = str(docs[0].get("name", doc_id))
        logger.info(
            "Usando documento de pautas mensual '%s' (%s).",
            doc_name,
            doc_id,
        )
        content_bytes: bytes = _execute_with_retry(
            service.files().export(fileId=doc_id, mimeType="text/plain"),
            f"export_monthly_guidelines({doc_name})",
        )
        text = content_bytes.decode("utf-8-sig").strip()
        if not text:
            raise DriveServiceError(
                f"El documento de pautas '{doc_name}' está vacío."
            )
        return text
    except HttpError as exc:
        raise DriveServiceError(
            f"Error de Google Drive al buscar pautas en carpeta {month_folder_id}: {exc}"
        ) from exc


def _list_folder_children_media(
    service: Resource,
    folder_id: str,
) -> list[dict[str, Any]]:
    query = f"'{folder_id}' in parents and trashed = false"
    children: list[dict[str, Any]] = []
    page_token: str | None = None
    while True:
        response = _execute_with_retry(
            service.files().list(
                q=query,
                spaces="drive",
                corpora="allDrives",
                fields=(
                    "nextPageToken, "
                    "files(id, name, mimeType, createdTime, modifiedTime, size, appProperties)"
                ),
                orderBy="name asc",
                pageSize=100,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ),
            f"list_folder_children({folder_id})",
        )
        children.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return children


_CAROUSEL_FOLDER_RE = re.compile(
    r"^(?:\[PUBLISHED\]\s*)?(?:\d+\s*[\.\-\)]\s*)?(?:Pro\s*Tip\s+)?\(CARRUSEL\)",
    re.IGNORECASE,
)


def is_carousel_folder_name(name: str) -> bool:
    """Return True only when a Drive subfolder uses the explicit `(CARRUSEL)` naming prefix."""
    return bool(_CAROUSEL_FOLDER_RE.match(name.strip()))


def _is_publications_folder_name(name: str) -> bool:
    return _normalize_match_text(name) in _PUBLICATIONS_FOLDER_NAMES


def ensure_month_structure(
    month_folder_id: str,
    credentials_path: Path | str | None = None,
) -> dict[str, str]:
    """Ensure `Estadísticas`, `Videos crudos`, and `Publicaciones` exist inside `YYYY/MM`."""
    service = _get_drive_client(credentials_path)
    stats_id, _ = _find_or_create_subfolder_ci(
        service,
        month_folder_id,
        {"estadistica", "estadisticas"},
        STATISTICS_FOLDER_NAME,
    )
    raw_id, _ = _find_or_create_subfolder_ci(
        service,
        month_folder_id,
        {"videos crudos", "video crudo"},
        RAW_VIDEOS_FOLDER_NAME,
    )
    pub_id, _ = _find_or_create_subfolder_ci(
        service,
        month_folder_id,
        _PUBLICATIONS_FOLDER_NAMES,
        PUBLICATIONS_FOLDER_NAME,
    )
    return {
        "estadisticas": stats_id,
        "videos_crudos": raw_id,
        "publicaciones": pub_id,
    }


def resolve_month_publications_folder_id(
    month_folder_id: str,
    credentials_path: Path | str | None = None,
    *,
    create_if_missing: bool = False,
) -> str:
    """Return `Publicaciones` subfolder ID inside `month_folder_id`, or `month_folder_id` if legacy."""
    service = _get_drive_client(credentials_path)
    if create_if_missing:
        dirs = ensure_month_structure(month_folder_id, credentials_path=credentials_path)
        return dirs["publicaciones"]

    children = _list_folder_children_media(service, month_folder_id)
    for item in children:
        if item.get("mimeType") == GOOGLE_FOLDER_MIME_TYPE and _is_publications_folder_name(
            str(item.get("name", ""))
        ):
            return str(item["id"])
    return month_folder_id


def list_month_media_files(
    month_folder_id: str,
    credentials_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """List single MP4/JPG/PNG files AND `(CARRUSEL)` subfolders (2-10 slides) inside `Publicaciones/` (or `month_folder_id` fallback)."""
    try:
        service = _get_drive_client(credentials_path)
        all_files = _list_folder_children_media(service, month_folder_id)

        pub_folder = next(
            (
                item
                for item in all_files
                if item.get("mimeType") == GOOGLE_FOLDER_MIME_TYPE
                and _is_publications_folder_name(str(item.get("name", "")))
            ),
            None,
        )
        if pub_folder is not None:
            all_files = _list_folder_children_media(service, str(pub_folder["id"]))

        results: list[dict[str, Any]] = []
        for item in all_files:
            if _is_supported_media(item):
                results.append(item)
                continue

            if item.get("mimeType") == GOOGLE_FOLDER_MIME_TYPE:
                folder_name = str(item.get("name", ""))
                folder_name_norm = _normalize_match_text(folder_name)
                if folder_name_norm in _IGNORED_MONTH_SUBFOLDERS:
                    continue
                if not is_carousel_folder_name(folder_name):
                    continue
                sub_children = [
                    c for c in _list_folder_children_media(service, str(item["id"])) if _is_supported_media(c)
                ]
                if 2 <= len(sub_children) <= 10:
                    carousel_entry = dict(item)
                    carousel_entry["is_carousel"] = True
                    carousel_entry["carousel_items"] = sub_children
                    carousel_entry["size"] = sum(int(c.get("size") or 0) for c in sub_children)
                    results.append(carousel_entry)
                elif len(sub_children) > 10:
                    logger.warning(
                        "Carpeta '%s' tiene %d archivos; Instagram admite máximo 10 en un carrusel (tomando primeros 10).",
                        folder_name,
                        len(sub_children),
                    )
                    carousel_entry = dict(item)
                    carousel_entry["is_carousel"] = True
                    carousel_entry["carousel_items"] = sub_children[:10]
                    carousel_entry["size"] = sum(int(c.get("size") or 0) for c in sub_children[:10])
                    results.append(carousel_entry)
                else:
                    logger.warning(
                        "Carpeta '%s' marcada con (CARRUSEL) tiene %d archivo(s) válido(s); necesita al menos 2.",
                        folder_name,
                        len(sub_children),
                    )

        return results
    except HttpError as exc:
        raise DriveServiceError(
            f"Error de Google Drive al listar carpeta mensual {month_folder_id}: {exc}"
        ) from exc


def list_pending_files(
    month_folder_id: str,
    state_path: Path | str | None = None,
    credentials_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """List MP4/JPG/JPEG/PNG files in `month_folder_id` not yet recorded as finalized in `state.json`."""
    state = load_state(state_path)
    recorded_files: dict[str, Any] = state["files"]
    media_files = list_month_media_files(month_folder_id, credentials_path=credentials_path)

    pending: list[dict[str, Any]] = []
    for file_meta in media_files:
        file_id = file_meta["id"]
        local_status = str(recorded_files.get(file_id, {}).get("status", "")).upper()
        if local_status in FINAL_SKIP_STATUSES:
            continue

        drive_status = str((file_meta.get("appProperties") or {}).get("status", "")).lower()
        if drive_status == "published":
            continue

        pending.append(file_meta)

    logger.info(
        "Escaneo de carpeta mensual (%s): %d multimedia, %d pendientes por procesar.",
        month_folder_id,
        len(media_files),
        len(pending),
    )
    return pending


def set_temp_public_link(
    file_id: str,
    credentials_path: Path | str | None = None,
) -> TempPublicLink:
    """Grant temporary public read permission and return the direct download URL."""
    try:
        service = _get_drive_client(credentials_path)
        permission = _execute_with_retry(
            service.permissions().create(
                fileId=file_id,
                body={"role": "reader", "type": "anyone"},
                fields="id",
                supportsAllDrives=True,
            ),
            f"set_temp_public_link({file_id})",
        )
        permission_id = permission["id"]
        direct_url = f"https://drive.google.com/uc?export=download&id={file_id}"
        logger.info(
            "Permiso público temporal creado para file_id=%s (permission_id=%s).",
            file_id,
            permission_id,
        )
        return TempPublicLink(url=direct_url, permission_id=permission_id)
    except HttpError as exc:
        raise DriveServiceError(
            f"No se pudo crear el permiso público temporal para {file_id}: {exc}"
        ) from exc


def revoke_public_permission(
    file_id: str,
    permission_id: str,
    credentials_path: Path | str | None = None,
) -> None:
    """Revoke temporary public permission without moving the file."""
    if not permission_id:
        return
    try:
        service = _get_drive_client(credentials_path)
        _execute_with_retry(
            service.permissions().delete(
                fileId=file_id,
                permissionId=permission_id,
                supportsAllDrives=True,
            ),
            f"revoke_public_permission({file_id})",
        )
        logger.info(
            "Permiso público %s revocado para file_id=%s.",
            permission_id,
            file_id,
        )
    except HttpError as exc:
        if exc.resp.status == 404:
            logger.warning(
                "El permiso %s de file_id=%s ya no existía al intentar revocarlo.",
                permission_id,
                file_id,
            )
        else:
            raise DriveServiceError(
                f"Error al revocar permiso {permission_id} de file_id={file_id}: {exc}"
            ) from exc


def mark_drive_file_published(
    file_id: str,
    credentials_path: Path | str | None = None,
) -> None:
    """Set `appProperties={'status': 'published'}` on the Drive file as secondary backup."""
    try:
        service = _get_drive_client(credentials_path)
        _execute_with_retry(
            service.files().update(
                fileId=file_id,
                body={"appProperties": {"status": "published"}},
                fields="id, appProperties",
                supportsAllDrives=True,
            ),
            f"mark_drive_file_published({file_id})",
        )
        logger.info(
            "Propiedad appProperties.status='published' guardada en Drive para file_id=%s.",
            file_id,
        )
    except HttpError as exc:
        logger.warning(
            "No se pudo escribir appProperties en Drive para file_id=%s (se mantiene respaldo en state.json): %s",
            file_id,
            exc,
        )


def clear_drive_file_published(
    file_id: str,
    credentials_path: Path | str | None = None,
) -> None:
    """Clear `appProperties.status` on a Drive file so it can be republished."""
    try:
        service = _get_drive_client(credentials_path)
        _execute_with_retry(
            service.files().update(
                fileId=file_id,
                body={"appProperties": {"status": ""}},
                fields="id, appProperties",
                supportsAllDrives=True,
            ),
            f"clear_drive_file_published({file_id})",
        )
    except HttpError as exc:
        logger.warning(
            "No se pudo limpiar appProperties en Drive para file_id=%s: %s",
            file_id,
            exc,
        )


def get_monthly_doc_metadata(
    month_folder_id: str,
    credentials_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return metadata (`id`, `name`, `modifiedTime`) of the newest Google Doc in `month_folder_id`, or None."""
    try:
        service = _get_drive_client(credentials_path)
        query = (
            f"'{month_folder_id}' in parents "
            f"and mimeType = '{GOOGLE_DOC_MIME_TYPE}' "
            "and trashed = false"
        )
        response = _execute_with_retry(
            service.files().list(
                q=query,
                spaces="drive",
                corpora="allDrives",
                fields="files(id, name, modifiedTime)",
                orderBy="modifiedTime desc",
                pageSize=10,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ),
            f"get_monthly_doc_metadata({month_folder_id})",
        )
        docs = response.get("files", [])
        return dict(docs[0]) if docs else None
    except HttpError as exc:
        raise DriveServiceError(
            f"Error de Google Drive buscando Google Doc en {month_folder_id}: {exc}"
        ) from exc


def find_previous_month_guidelines_text(
    root_folder_id: str,
    year_str: str,
    month_str: str,
    credentials_path: Path | str | None = None,
    lookback_months: int = 12,
) -> str | None:
    """Walk backwards up to `lookback_months` to locate and export the latest previous `Pautas` doc."""
    year = int(year_str)
    month = int(month_str)

    try:
        service = _get_drive_client(credentials_path)
        for _ in range(lookback_months):
            month -= 1
            if month < 1:
                month = 12
                year -= 1

            prev_year_id = _find_subfolder_id(service, root_folder_id, str(year))
            if not prev_year_id:
                continue
            prev_month_id = _find_subfolder_id(service, prev_year_id, f"{month:02d}")
            if not prev_month_id:
                continue

            doc_meta = get_monthly_doc_metadata(prev_month_id, credentials_path=credentials_path)
            if doc_meta:
                logger.info(
                    "Usando pautas de referencia del mes anterior %04d/%02d ('%s').",
                    year,
                    month,
                    doc_meta.get("name", doc_meta["id"]),
                )
                return get_guidelines_text(
                    str(doc_meta["id"]),
                    credentials_path=credentials_path,
                )
    except Exception as exc:
        logger.warning("No se pudo obtener pautas del mes anterior: %s", exc)

    return None


@dataclass(frozen=True, slots=True)
class RolloverResult:
    """Summary of unpublished media moved from the previous month into the newly created month."""

    previous_period: str
    moved_names: list[str]
    scheduled_names: list[str]
    skipped_published_count: int


def move_unpublished_media_from_previous_month(
    *,
    root_folder_id: str,
    new_month_folder_id: str,
    year_str: str,
    month_str: str,
    state_path: Path | str | None = None,
    credentials_path: Path | str | None = None,
    lookback_months: int = 12,
    target_publications_folder_id: str | None = None,
) -> RolloverResult:
    """Move unpublished media files and `(CARRUSEL)` folders from the previous month to `new_month_folder_id` (or its `Publicaciones/` folder)."""
    period_key = f"{year_str.strip()}/{month_str.strip().zfill(2)}"
    state = load_state(state_path)
    if period_key in state.get("rollover_months", {}):
        return RolloverResult(
            previous_period="",
            moved_names=[],
            scheduled_names=[],
            skipped_published_count=0,
        )

    service = _get_drive_client(credentials_path)
    year = int(year_str)
    month = int(month_str)
    prev_month_folder_id: str | None = None
    prev_period = ""

    for _ in range(lookback_months):
        month -= 1
        if month < 1:
            month = 12
            year -= 1
        prev_year_id = _find_subfolder_id(service, root_folder_id, str(year))
        if not prev_year_id:
            continue
        candidate_id = _find_subfolder_id(service, prev_year_id, f"{month:02d}")
        if candidate_id and candidate_id != new_month_folder_id:
            prev_month_folder_id = candidate_id
            prev_period = f"{year:04d}/{month:02d}"
            break

    if not prev_month_folder_id:
        return RolloverResult(
            previous_period="",
            moved_names=[],
            scheduled_names=[],
            skipped_published_count=0,
        )

    children = _list_folder_children_media(service, prev_month_folder_id)
    source_parent_id = prev_month_folder_id
    prev_pub_folder = next(
        (
            item
            for item in children
            if item.get("mimeType") == GOOGLE_FOLDER_MIME_TYPE
            and _is_publications_folder_name(str(item.get("name", "")))
        ),
        None,
    )
    if prev_pub_folder is not None:
        source_parent_id = str(prev_pub_folder["id"])
        children = _list_folder_children_media(service, source_parent_id)
    destination_parent_id = target_publications_folder_id or new_month_folder_id
    recorded_files: dict[str, Any] = state.get("files", {})
    published_file_ids: set[str] = {
        str(rec.get("file_id", "")).strip()
        for rec in (state.get("media_posts") or {}).values()
        if isinstance(rec, dict) and rec.get("file_id")
    }
    published_headers_clean = {
        _normalize_match_text(_strip_published_marker(k))
        for k in (state.get("published_guideline_headers") or {})
    }

    # Cross-check previous month's Pautas doc for `[PUBLICADO]` entries linked to files
    try:
        prev_guidelines_text = get_monthly_guidelines(
            prev_month_folder_id,
            credentials_path=credentials_path,
        )
        for entry in parse_guidelines_entries(prev_guidelines_text):
            norm_h = _normalize_match_text(_strip_published_marker(entry.header))
            if entry.is_marked_published or norm_h in published_headers_clean:
                matched = _match_entry_to_drive_file(entry, children, recorded_files)
                if matched and matched.get("id"):
                    published_file_ids.add(str(matched["id"]))
    except Exception:
        pass

    moved_names: list[str] = []
    scheduled_names: list[str] = []
    reset_file_ids: list[str] = []
    skipped_published_count = 0

    for item in children:
        fid = str(item.get("id", "")).strip()
        name = str(item.get("name", "")).strip()
        if not fid:
            continue

        is_media = _is_supported_media(item)
        is_carousel = item.get("mimeType") == GOOGLE_FOLDER_MIME_TYPE and is_carousel_folder_name(name)
        if not (is_media or is_carousel):
            continue

        rec = recorded_files.get(fid, {}) if isinstance(recorded_files.get(fid), dict) else {}
        local_status = str(rec.get("status", "")).upper()
        drive_app_status = str((item.get("appProperties") or {}).get("status", "")).lower()
        is_published_or_discarded = (
            local_status in {"PUBLISHED", "DISCARDED"}
            or drive_app_status == "published"
            or bool(_PUBLISHED_HEADER_TAG_RE.search(name))
            or fid in published_file_ids
        )
        if is_published_or_discarded:
            skipped_published_count += 1
            continue

        _execute_with_retry(
            service.files().update(
                fileId=fid,
                addParents=destination_parent_id,
                removeParents=source_parent_id,
                fields="id, parents",
                supportsAllDrives=True,
            ),
            f"move_unpublished_to_new_month({fid})",
        )
        moved_names.append(name or fid)
        if local_status == "APPROVED":
            scheduled_names.append(name or fid)
        elif local_status in {"ALREADY_IN_GUIDELINES", "PENDING_APPROVAL"}:
            reset_file_ids.append(fid)

    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            fresh_state = _read_state_unlocked(path)
        except DriveServiceError:
            fresh_state = _empty_state()
        for r_fid in reset_file_ids:
            fresh_state["files"].pop(r_fid, None)
        fresh_state["rollover_months"][period_key] = {
            "from_period": prev_period,
            "moved_names": moved_names,
            "scheduled_names": scheduled_names,
            "skipped_published_count": skipped_published_count,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        _save_state_unlocked(fresh_state, path)

    logger.info(
        "Cierre de mes (%s -> %s): %d archivo(s) no publicado(s) movido(s), %d publicado(s)/descartado(s) conservado(s).",
        prev_period,
        period_key,
        len(moved_names),
        skipped_published_count,
    )
    return RolloverResult(
        previous_period=prev_period,
        moved_names=moved_names,
        scheduled_names=scheduled_names,
        skipped_published_count=skipped_published_count,
    )


def _utf16_len(text: str) -> int:
    """Return length in UTF-16 code units as required by Google Docs API ranges."""
    return len(text.encode("utf-16-le")) // 2


def _build_entry_style_requests(
    *,
    entry_start: int,
    entry_lines: list[str],
    bold_prefixes: tuple[str, ...],
    trailing_newlines: int = 1,
) -> list[dict[str, Any]]:
    """Build Google Docs API style requests: `HEADING_3` header + `NORMAL_TEXT` body with bold keys."""
    if not entry_lines:
        return []

    joined = "\n".join(entry_lines)
    block_end = entry_start + _utf16_len(joined) + (1 if trailing_newlines > 0 else 0)
    requests: list[dict[str, Any]] = [
        {
            "updateParagraphStyle": {
                "range": {"startIndex": entry_start, "endIndex": block_end},
                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                "fields": "namedStyleType",
            }
        }
    ]

    header_line = entry_lines[0]
    header_len = _utf16_len(header_line)
    header_range_end = max(entry_start + 1, entry_start + header_len)
    requests.append(
        {
            "updateParagraphStyle": {
                "range": {"startIndex": entry_start, "endIndex": header_range_end},
                "paragraphStyle": {"namedStyleType": "HEADING_3"},
                "fields": "namedStyleType",
            }
        }
    )
    requests.append(
        {
            "updateTextStyle": {
                "range": {"startIndex": entry_start, "endIndex": header_range_end},
                "textStyle": {"bold": True},
                "fields": "bold,fontSize",
            }
        }
    )

    body_start = entry_start + header_len + 1
    if body_start < block_end:
        requests.append(
            {
                "updateTextStyle": {
                    "range": {"startIndex": body_start, "endIndex": block_end},
                    "textStyle": {"bold": False},
                    "fields": "bold,fontSize",
                }
            }
        )

    cursor = body_start
    ordered_prefixes = tuple(sorted(bold_prefixes, key=len, reverse=True))
    for line in entry_lines[1:]:
        line_len = _utf16_len(line)
        matched_prefix = next((p for p in ordered_prefixes if line.startswith(p)), None)
        if matched_prefix:
            prefix_len = _utf16_len(matched_prefix)
            if prefix_len > 0:
                requests.append(
                    {
                        "updateTextStyle": {
                            "range": {
                                "startIndex": cursor,
                                "endIndex": cursor + prefix_len,
                            },
                            "textStyle": {"bold": True},
                            "fields": "bold",
                        }
                    }
                )
        cursor += line_len + 1

    return requests


def _lines_to_html_paragraphs(
    lines: list[str],
    bold_prefixes: tuple[str, ...] = (),
    *,
    entry_header_as_h3: bool = False,
) -> str:
    paragraphs: list[str] = []
    ordered_prefixes = tuple(sorted(bold_prefixes, key=len, reverse=True))
    for idx, raw_line in enumerate(lines):
        line = raw_line.rstrip()
        if not line:
            paragraphs.append(
                '<p style="margin:0;padding:0;font-family:Arial;font-size:11pt;line-height:1.15;height:11pt;">'
                '<span style="font-family:Arial;font-size:11pt;"></span></p>'
            )
            continue

        escaped = html_lib.escape(line)
        is_divider = line.startswith("===")
        is_entry_h3 = entry_header_as_h3 and not is_divider and (
            _match_entry_header(line) is not None or idx == 0
        )
        if is_entry_h3:
            paragraphs.append(
                '<h3 style="margin:10pt 0 2pt 0;padding:0;font-family:Arial;font-size:13pt;font-weight:700;">'
                f"{escaped}</h3>"
            )
            continue

        is_header = idx == 0 or is_divider
        matched_prefix = next((p for p in ordered_prefixes if line.startswith(p)), None)

        if is_header:
            inner = f'<span style="font-family:Arial;font-size:11pt;font-weight:700;">{escaped}</span>'
        elif matched_prefix:
            rest = html_lib.escape(line[len(matched_prefix) :])
            inner = (
                f'<span style="font-family:Arial;font-size:11pt;font-weight:700;">'
                f"{html_lib.escape(matched_prefix)}</span>"
                f'<span style="font-family:Arial;font-size:11pt;">{rest}</span>'
            )
        else:
            inner = f'<span style="font-family:Arial;font-size:11pt;">{escaped}</span>'

        paragraphs.append(
            f'<p style="margin:0;padding:0;font-family:Arial;font-size:11pt;line-height:1.15;">{inner}</p>'
        )
    return "".join(paragraphs)


def create_monthly_guidelines_doc(
    month_folder_id: str,
    plain_text_content: str,
    doc_title: str = "Pautas",
    credentials_path: Path | str | None = None,
) -> str:
    """Create a new Google Doc named `Pautas` inside `month_folder_id` from formatted text."""
    lines = plain_text_content.splitlines()
    body_html = _lines_to_html_paragraphs(
        lines,
        bold_prefixes=_ENTRY_BOLD_PREFIXES,
        entry_header_as_h3=True,
    )
    full_html = f"<html><body>{body_html}</body></html>"

    try:
        service = _get_drive_client(credentials_path)
        media = MediaInMemoryUpload(
            full_html.encode("utf-8"),
            mimetype="text/html",
            resumable=False,
        )
        created = _execute_with_retry(
            service.files().create(
                body={
                    "name": doc_title,
                    "mimeType": GOOGLE_DOC_MIME_TYPE,
                    "parents": [month_folder_id],
                },
                media_body=media,
                fields="id, name",
                supportsAllDrives=True,
            ),
            f"create_monthly_guidelines_doc({month_folder_id})",
        )
        doc_id = str(created["id"])
        logger.info(
            "Documento '%s' creado automáticamente en Drive (id=%s, folder=%s).",
            doc_title,
            doc_id,
            month_folder_id,
        )
        return doc_id
    except HttpError as exc:
        if _is_storage_quota_error(exc):
            sa_email = ""
            try:
                sa_email = _get_service_account_email(_resolve_credentials_path(credentials_path))
            except Exception:
                pass
            raise DriveStorageQuotaError(
                _format_storage_quota_message(doc_title, month_folder_id, sa_email)
            ) from exc
        raise DriveServiceError(
            f"Error creando el documento '{doc_title}' en carpeta {month_folder_id}: {exc}"
        ) from exc


def compute_next_numbering_and_filename(
    month_folder_id: str,
    guidelines_text: str,
    post_category: str,
    short_title: str,
    original_filename: str,
    credentials_path: Path | str | None = None,
    is_carousel: bool = False,
    is_story: bool = False,
) -> tuple[str, str]:
    """Compute the next sequential doc header and Drive filename (`NN. <original_filename>`)."""
    service = _get_drive_client(credentials_path)
    query = f"'{month_folder_id}' in parents and trashed = false"
    all_files: list[dict[str, Any]] = []
    page_token: str | None = None

    while True:
        response = _execute_with_retry(
            service.files().list(
                q=query,
                spaces="drive",
                corpora="allDrives",
                fields="nextPageToken, files(id, name, mimeType)",
                pageSize=100,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ),
            f"scan_numbering({month_folder_id})",
        )
        all_files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    pub_folder = next(
        (
            f
            for f in all_files
            if f.get("mimeType") == GOOGLE_FOLDER_MIME_TYPE
            and _is_publications_folder_name(str(f.get("name", "")))
        ),
        None,
    )
    if pub_folder is not None:
        all_files = _list_folder_children_media(service, str(pub_folder["id"]))

    max_drive_num = 0
    for f in all_files:
        is_carousel_folder = (
            f.get("mimeType") == GOOGLE_FOLDER_MIME_TYPE
            and is_carousel_folder_name(str(f.get("name", "")))
        )
        if not (_is_supported_media(f) or is_carousel_folder):
            continue
        name = str(f.get("name", ""))
        m = re.match(r"^\s*(\d+)\b", name)
        if m:
            max_drive_num = max(max_drive_num, int(m.group(1)))

    parsed_entries = parse_guidelines_entries(guidelines_text)
    max_doc_num = 0
    for line in guidelines_text.splitlines():
        stripped = line.strip()
        m_main = re.match(r"^(\d+)\.\s+\S+", stripped)
        if m_main:
            max_doc_num = max(max_doc_num, int(m_main.group(1)))
        m_protip = re.match(r"^Pro\s*Tip\s+(\d+)\s*:", stripped, flags=re.IGNORECASE)
        if m_protip:
            max_doc_num = max(max_doc_num, int(m_protip.group(1)))
        m_story = re.match(r"^Historia\s+(\d+)\s*:", stripped, flags=re.IGNORECASE)
        if m_story:
            max_doc_num = max(max_doc_num, int(m_story.group(1)))

    # If all entries are numbered strictly for Drive files, fall back to numbered count only if empty
    if max_doc_num == 0 and max_drive_num == 0:
        max_doc_num = len(parsed_entries)

    next_num = max(max_drive_num, max_doc_num) + 1

    # Keep the original Drive filename intact (never inject AI-suggested short_title/hook).
    raw_original = (original_filename or "").strip()
    unnumbered_name = re.sub(r"^\s*\d{1,3}\.\s+", "", raw_original).strip()
    if not unnumbered_name:
        ext_fallback = "" if is_carousel else (Path(raw_original).suffix or ".mp4")
        unnumbered_name = f"Publicación{ext_fallback}"

    if is_carousel:
        base_doc_name = unnumbered_name
    else:
        suffix = Path(unnumbered_name).suffix
        if suffix and suffix.lower() in SUPPORTED_EXTENSIONS:
            base_doc_name = unnumbered_name[: -len(suffix)].strip() or "Publicación"
        else:
            base_doc_name = Path(unnumbered_name).stem.strip() or unnumbered_name

    # Unified chronological sequence number across both Drive (`NN. file.ext`) and Pautas (`NN. file`).
    new_filename = f"{next_num:02d}. {unnumbered_name}"
    doc_header = f"{next_num:02d}. {base_doc_name}"

    return doc_header, new_filename


def format_guideline_entry_lines(
    doc_header: str,
    scheduled_dt: datetime,
    promote_in_ads: bool,
    ads_recommendation: str,
    hook_title: str,
    caption: str,
    hashtags: str,
    has_keyword_cta: bool = False,
    keyword: str = "",
    target_link: str = "",
    dm_message: str = "",
    public_reply_text: str = "",
    is_story: bool = False,
) -> list[str]:
    """Format an approved proposal into the exact multi-line structure used in `Pautas`."""
    weekday_name = SPANISH_WEEKDAYS[scheduled_dt.weekday()]
    fecha_str = f"{weekday_name} {scheduled_dt.strftime('%d/%m/%Y')}"
    horario_str = f"{scheduled_dt.strftime('%H:%M')} hrs"
    story_mode = is_story or bool(re.match(r"^Historia\s+\d+\s*:", doc_header.strip(), flags=re.IGNORECASE))

    clean_ads = ads_recommendation.strip()
    norm_ads = _normalize_match_text(clean_ads)
    if story_mode and not promote_in_ads:
        ads_line = "No aplica (Historia de 24h en Instagram)."
    elif promote_in_ads:
        if not clean_ads or norm_ads in {"si", "sí"}:
            ads_line = "SÍ"
        elif norm_ads.startswith("si ") or norm_ads.startswith("si("):
            ads_line = clean_ads
        else:
            ads_line = f"SÍ ({clean_ads})"
    else:
        if not clean_ads or norm_ads in {"no", "organico"} or norm_ads.startswith("no aplica"):
            ads_line = "Orgánico."
        elif norm_ads.startswith("organico"):
            ads_line = clean_ads
        else:
            ads_line = f"Orgánico ({clean_ads})"

    lines = [
        doc_header,
        f"Fecha: {fecha_str}",
        f"Horario: {horario_str}",
        f"Pauta en Meta Ads: {ads_line}",
        f"Título / Gancho: {hook_title.strip()}",
    ]
    if story_mode:
        note_clean = caption.strip()
        if note_clean:
            note_lines = [ln.strip() for ln in note_clean.splitlines() if ln.strip()]
            if len(note_lines) == 1:
                lines.append(f"Nota / Comentario: {note_lines[0]}")
            else:
                lines.append("Nota / Comentario:")
                lines.extend(note_lines)
        return lines

    lines.extend(
        [
            "Caption:",
            *[line for line in caption.strip().splitlines()],
            f"Hashtags: {hashtags.strip()}",
        ]
    )
    if has_keyword_cta and keyword.strip():
        dm_detail = f"Palabra clave '{keyword.strip().upper()}'"
        if target_link.strip():
            dm_detail += f" -> {target_link.strip()}"
        lines.append(f"DM automático: {dm_detail}")
        if public_reply_text.strip():
            lines.append(f"Respuesta pública: {public_reply_text.strip()}")
        if dm_message.strip():
            dm_lines = [ln.rstrip() for ln in dm_message.strip().splitlines()]
            if len(dm_lines) == 1:
                lines.append(f"Mensaje DM: {dm_lines[0]}")
            else:
                lines.append("Mensaje DM:")
                lines.extend(dm_lines)
    return lines


def _parse_entry_lines_dt(entry_lines: list[str]) -> datetime | None:
    """Extract scheduled `(Fecha, Horario)` datetime from a formatted entry block."""
    fecha_raw = ""
    horario_raw = ""
    for line in entry_lines:
        stripped = line.strip()
        norm = _normalize_match_text(stripped)
        if norm.startswith("fecha:"):
            fecha_raw = stripped.split(":", 1)[1].strip()
        elif norm.startswith("horario:"):
            horario_raw = stripped.split(":", 1)[1].strip()
    if not fecha_raw:
        return None
    return _parse_fecha_horario(fecha_raw, horario_raw)


@dataclass(frozen=True, slots=True)
class _DocEntrySpan:
    start_index: int
    end_index: int
    header: str
    scheduled_dt: datetime | None


def _extract_doc_paragraphs_and_entries(
    doc: dict[str, Any],
) -> tuple[int, list[tuple[int, int, str]], list[_DocEntrySpan]]:
    """Extract body paragraphs and chronological entry spans from a Google Docs document."""
    content = doc.get("body", {}).get("content", [])
    doc_end_index = content[-1].get("endIndex", 1) if content else 1

    paragraphs: list[tuple[int, int, str]] = []
    for elem in content:
        para = elem.get("paragraph")
        if not para:
            continue
        start_i = int(elem.get("startIndex", 0))
        end_i = int(elem.get("endIndex", 0))
        text_parts = [
            el.get("textRun", {}).get("content", "")
            for el in para.get("elements", [])
        ]
        paragraphs.append((start_i, end_i, "".join(text_parts).strip()))

    search_from = 0
    for idx, (_, _, ptext) in enumerate(paragraphs):
        if re.match(r"^===\s*PAUTAS DEL MES\b", ptext, re.IGNORECASE):
            search_from = idx + 1
            break

    header_indices = [
        idx
        for idx in range(search_from, len(paragraphs))
        if _match_entry_header(paragraphs[idx][2]) is not None
    ]
    spans: list[_DocEntrySpan] = []
    for pos, h_idx in enumerate(header_indices):
        span_start = paragraphs[h_idx][0]
        span_end = (
            paragraphs[header_indices[pos + 1]][0]
            if pos + 1 < len(header_indices)
            else max(span_start + 1, doc_end_index - 1)
        )
        block_end_para = header_indices[pos + 1] if pos + 1 < len(header_indices) else len(paragraphs)
        block_texts = [paragraphs[i][2] for i in range(h_idx, block_end_para)]
        spans.append(
            _DocEntrySpan(
                start_index=span_start,
                end_index=span_end,
                header=paragraphs[h_idx][2],
                scheduled_dt=_parse_entry_lines_dt(block_texts),
            )
        )
    return doc_end_index, paragraphs, spans


def append_entry_to_monthly_doc(
    doc_id: str,
    entry_lines: list[str],
    credentials_path: Path | str | None = None,
    *,
    bold_prefixes: tuple[str, ...] | None = None,
    sort_chronologically: bool = True,
) -> str:
    """Insert an approved post entry in chronological `(Fecha, Horario)` order inside `Pautas`."""
    resolved_prefixes = bold_prefixes if bold_prefixes is not None else _ENTRY_BOLD_PREFIXES
    new_dt = _parse_entry_lines_dt(entry_lines) if sort_chronologically else None

    try:
        docs_service = _get_docs_client(credentials_path)
        doc = _execute_with_retry(
            docs_service.documents().get(documentId=doc_id),
            f"docs_get({doc_id})",
        )
        end_index, paragraphs, spans = _extract_doc_paragraphs_and_entries(doc)
        target_span = (
            next(
                (s for s in spans if s.scheduled_dt is not None and s.scheduled_dt > new_dt),
                None,
            )
            if new_dt is not None
            else None
        )

        if target_span is not None:
            insert_index = target_span.start_index
            plain_block = "\n".join(entry_lines) + "\n\n"
            entry_start = insert_index
        else:
            insert_index = max(1, end_index - 1)
            prev_text = paragraphs[-1][2] if paragraphs else ""
            if prev_text:
                plain_block = "\n" + "\n".join(entry_lines) + "\n"
                entry_start = insert_index + 1
            else:
                plain_block = "\n".join(entry_lines) + "\n\n"
                entry_start = insert_index

        requests: list[dict[str, Any]] = [
            {
                "insertText": {
                    "location": {"index": insert_index},
                    "text": plain_block,
                }
            }
        ]
        requests.extend(
            _build_entry_style_requests(
                entry_start=entry_start,
                entry_lines=entry_lines,
                bold_prefixes=resolved_prefixes,
                trailing_newlines=1,
            )
        )

        _execute_with_retry(
            docs_service.documents().batchUpdate(
                documentId=doc_id,
                body={"requests": requests},
            ),
            f"docs_append({doc_id})",
        )
        logger.info("Pauta anexada al Google Doc %s mediante Google Docs API.", doc_id)
        return "docs_api"
    except HttpError as docs_exc:
        if docs_exc.resp.status not in {403, 404}:
            raise DriveServiceError(
                f"Error de Google Docs API al actualizar {doc_id}: {docs_exc}"
            ) from docs_exc
        logger.warning(
            "Google Docs API no disponible (%s); usando respaldo por Drive HTML para anexar al Doc %s.",
            docs_exc.resp.status,
            doc_id,
        )

    try:
        drive_service = _get_drive_client(credentials_path)
        html_bytes: bytes = _execute_with_retry(
            drive_service.files().export(fileId=doc_id, mimeType="text/html"),
            f"export_html_for_append({doc_id})",
        )
        current_html = html_bytes.decode("utf-8")

        new_paragraphs = _lines_to_html_paragraphs(
            [""] + entry_lines,
            bold_prefixes=resolved_prefixes,
            entry_header_as_h3=True,
        )
        if "</body>" in current_html:
            updated_html = current_html.replace("</body>", f"{new_paragraphs}</body>", 1)
        else:
            updated_html = current_html + new_paragraphs

        media = MediaInMemoryUpload(
            updated_html.encode("utf-8"),
            mimetype="text/html",
            resumable=False,
        )
        _execute_with_retry(
            drive_service.files().update(
                fileId=doc_id,
                media_body=media,
                fields="id, name",
                supportsAllDrives=True,
            ),
            f"drive_html_append({doc_id})",
        )
        logger.info("Pauta anexada al Google Doc %s mediante respaldo Drive HTML.", doc_id)
        return "drive_html_fallback"
    except HttpError as drive_exc:
        raise DriveServiceError(
            f"Error al anexar pauta en Google Doc {doc_id}: {drive_exc}"
        ) from drive_exc


def upload_file_to_drive(
    local_path: Path | str,
    parent_folder_id: str,
    filename: str,
    mime_type: str = "video/mp4",
    credentials_path: Path | str | None = None,
) -> dict[str, Any]:
    """Upload a local media file into `parent_folder_id` on Google Drive and return its metadata."""
    file_path = Path(local_path)
    if not file_path.is_file():
        raise DriveServiceError(f"Archivo local no encontrado para subir a Drive: {file_path}")

    try:
        service = _get_drive_client(credentials_path)
        media = MediaFileUpload(str(file_path), mimetype=mime_type, resumable=True)
        created = _execute_with_retry(
            service.files().create(
                body={"name": filename, "parents": [parent_folder_id]},
                media_body=media,
                fields="id, name, mimeType, size",
                supportsAllDrives=True,
            ),
            f"upload_file_to_drive({filename})",
        )
        logger.info(
            "Archivo subido a Google Drive: '%s' (id=%s, parent=%s).",
            created.get("name", filename),
            created.get("id"),
            parent_folder_id,
        )
        return dict(created)
    except HttpError as exc:
        if _is_storage_quota_error(exc):
            sa_email = ""
            try:
                sa_email = _get_service_account_email(_resolve_credentials_path(credentials_path))
            except Exception:
                pass
            raise DriveStorageQuotaError(
                _format_storage_quota_message(filename, parent_folder_id, sa_email)
            ) from exc
        raise DriveServiceError(
            f"Error subiendo '{filename}' a Google Drive (carpeta {parent_folder_id}): {exc}"
        ) from exc


def rename_drive_file(
    file_id: str,
    new_name: str,
    credentials_path: Path | str | None = None,
) -> str:
    """Rename a file in Google Drive while preserving its immutable `file_id`."""
    try:
        service = _get_drive_client(credentials_path)
        updated = _execute_with_retry(
            service.files().update(
                fileId=file_id,
                body={"name": new_name},
                fields="id, name",
                supportsAllDrives=True,
            ),
            f"rename_drive_file({file_id})",
        )
        final_name = str(updated.get("name", new_name))
        logger.info("Archivo en Drive renombrado: file_id=%s -> '%s'.", file_id, final_name)
        return final_name
    except HttpError as exc:
        raise DriveServiceError(
            f"Error al renombrar archivo {file_id} a '{new_name}': {exc}"
        ) from exc


def download_drive_file_to_temp(
    file_id: str,
    filename: str,
    credentials_path: Path | str | None = None,
) -> Path:
    """Download a Drive media file to a temporary local path for multimodal Gemini analysis."""
    suffix = Path(filename).suffix or ".mp4"
    tmp = tempfile.NamedTemporaryFile(prefix="nhc_media_", suffix=suffix, delete=False)
    tmp_path = Path(tmp.name)

    try:
        service = _get_drive_client(credentials_path)
        request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        downloader = MediaIoBaseDownload(tmp, request, chunksize=8 * 1024 * 1024)
        done = False
        while not done:
            _, done = downloader.next_chunk(num_retries=2)
        tmp.close()
        logger.info(
            "Archivo '%s' descargado temporalmente para análisis multimodal (%d bytes).",
            filename,
            tmp_path.stat().st_size,
        )
        return tmp_path
    except Exception as exc:
        try:
            tmp.close()
        except Exception:
            pass
        tmp_path.unlink(missing_ok=True)
        raise DriveServiceError(
            f"Error descargando '{filename}' ({file_id}) para análisis IA: {exc}"
        ) from exc


@dataclass(slots=True)
class GuidelineEntry:
    """Structured representation of one entry inside the monthly `Pautas` Google Doc."""

    header: str
    post_category: Literal["MAIN", "PRO_TIP"]
    short_title: str
    fecha_raw: str
    horario_raw: str
    scheduled_dt: datetime | None
    ads_raw: str
    promote_in_ads: bool
    ads_daily_budget_usd: float
    ads_duration_days: int
    hook_title: str
    caption: str
    hashtags: str
    has_keyword_cta: bool
    keyword: str
    target_link: str
    raw_block: str
    dm_message: str = ""
    public_reply_text: str = ""
    is_marked_published: bool = False


@dataclass(slots=True)
class UnpublishedGuidelineItem:
    """An entry from `Pautas` (pending, queued, overdue, or already published)."""

    entry: GuidelineEntry
    drive_file: dict[str, Any] | None
    local_status: str
    is_overdue: bool
    has_active_job: bool
    is_published: bool = False
    published_reason: str = ""


_ENTRY_BOLD_PREFIXES = (
    "Fecha:",
    "Horario:",
    "Pauta en Meta Ads:",
    "Título / Gancho:",
    "Caption:",
    "Nota / Comentario:",
    "Hashtags:",
    "DM automático:",
    "Respuesta pública:",
    "Mensaje DM:",
)


_PUBLISHED_HEADER_TAG_RE = re.compile(r"[ \t]*\[(?:PUBLICADO|PUBLISHED)\][ \t]*", re.IGNORECASE)


def _strip_published_marker(text: str) -> str:
    return _PUBLISHED_HEADER_TAG_RE.sub(" ", text).strip()


def _match_entry_header(line: str) -> tuple[Literal["MAIN", "PRO_TIP"], str] | None:
    stripped = line.strip()
    if not stripped:
        return None
    m_protip = re.match(r"^Pro\s*Tip\s+\d+\s*:\s*(.+)$", stripped, flags=re.IGNORECASE)
    if m_protip:
        return "PRO_TIP", _strip_published_marker(m_protip.group(1).strip())
    m_story = re.match(r"^Historia\s+\d+\s*:\s*(.+)$", stripped, flags=re.IGNORECASE)
    if m_story:
        return "PRO_TIP", _strip_published_marker(m_story.group(1).strip())
    m_nofile = re.match(r"^\[Sin\s+archivo\]\s+(.+)$", stripped, flags=re.IGNORECASE)
    if m_nofile:
        return "MAIN", _strip_published_marker(m_nofile.group(1).strip())
    m_main = re.match(r"^\d+\.\s+(.+)$", stripped)
    if m_main:
        title = _strip_published_marker(m_main.group(1).strip())
        if title.lower().startswith("título"):
            return None
        return "MAIN", title
    return None


def _parse_fecha_horario(
    fecha_raw: str,
    horario_raw: str,
    default_tz: tzinfo | None = None,
) -> datetime | None:
    tz = default_tz or resolve_timezone()
    date_match = re.search(r"(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?", fecha_raw)
    if not date_match:
        iso_match = re.search(r"(\d{4})-(\d{2})-(\d{2})", fecha_raw)
        if not iso_match:
            return None
        year, month, day = int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
    else:
        day = int(date_match.group(1))
        month = int(date_match.group(2))
        year_raw = date_match.group(3)
        if year_raw:
            year = int(year_raw)
            if year < 100:
                year += 2000
        else:
            year = datetime.now().year

    hour, minute = 18, 0
    time_match = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm|a\.m\.|p\.m\.)?", horario_raw, re.IGNORECASE)
    if time_match:
        hour = int(time_match.group(1))
        minute = int(time_match.group(2))
        ampm = (time_match.group(3) or "").lower().replace(".", "")
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0

    try:
        return datetime(year, month, day, hour, minute, tzinfo=tz)
    except ValueError:
        return None


def _parse_ads_field(ads_raw: str) -> tuple[bool, float, int]:
    norm = _normalize_match_text(ads_raw)
    if norm.startswith("si"):
        budget_m = re.search(r"\$\s*(\d+(?:[.,]\d+)?)", ads_raw)
        days_m = re.search(r"(\d+)\s*d[ií]as?", ads_raw, re.IGNORECASE)
        budget = float(budget_m.group(1).replace(",", ".")) if budget_m else 4.0
        days = int(days_m.group(1)) if days_m else 5
        return True, budget, days
    return False, 0.0, 0


def _parse_dm_field(dm_raw: str) -> tuple[bool, str, str]:
    if not dm_raw.strip():
        return False, "", ""
    kw_m = re.search(r"['\"]([A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9_-]+)['\"]", dm_raw)
    link_m = re.search(r"(https?://\S+)", dm_raw)
    keyword = kw_m.group(1).upper() if kw_m else ""
    link = link_m.group(1).strip() if link_m else ""
    return bool(keyword), keyword, link


def parse_guidelines_entries(
    guidelines_text: str,
    default_tz: tzinfo | None = None,
) -> list[GuidelineEntry]:
    """Parse structured post entries (`N. Título` / `Pro Tip N: Título`) from `Pautas`."""
    lines = guidelines_text.splitlines()
    start_idx = 0
    for idx, line in enumerate(lines):
        if re.match(r"^===\s*PAUTAS DEL MES\b", line.strip(), re.IGNORECASE):
            start_idx = idx + 1
            break

    blocks: list[tuple[str, Literal["MAIN", "PRO_TIP"], str, list[str]]] = []
    current_header = ""
    current_cat: Literal["MAIN", "PRO_TIP"] = "MAIN"
    current_title = ""
    current_lines: list[str] = []

    for line in lines[start_idx:]:
        matched = _match_entry_header(line)
        if matched:
            if current_header:
                blocks.append((current_header, current_cat, current_title, current_lines))
            current_cat, current_title = matched
            current_header = line.strip()
            current_lines = [line.rstrip()]
        elif current_header:
            current_lines.append(line.rstrip())

    if current_header:
        blocks.append((current_header, current_cat, current_title, current_lines))

    entries: list[GuidelineEntry] = []
    for header, cat, title, block_lines in blocks:
        # Trim trailing empty lines
        while block_lines and not block_lines[-1].strip():
            block_lines.pop()

        fecha_raw = ""
        horario_raw = ""
        ads_raw = ""
        hook_title = ""
        hashtags = ""
        dm_raw = ""
        public_reply_text = ""
        dm_message_lines: list[str] = []
        caption_lines: list[str] = []
        active_multiline: str = ""

        for raw in block_lines[1:]:
            s = raw.strip()
            lower_s = _normalize_match_text(s)
            if lower_s.startswith("fecha:"):
                active_multiline = ""
                fecha_raw = s.split(":", 1)[1].strip()
            elif lower_s.startswith("horario:"):
                active_multiline = ""
                horario_raw = s.split(":", 1)[1].strip()
            elif lower_s.startswith("pauta en meta ads:"):
                active_multiline = ""
                ads_raw = s.split(":", 1)[1].strip()
            elif lower_s.startswith("titulo / gancho:") or lower_s.startswith("titulo/gancho:"):
                active_multiline = ""
                hook_title = s.split(":", 1)[1].strip()
            elif lower_s.startswith("caption:") or lower_s.startswith("nota / comentario:") or lower_s.startswith("nota/comentario:"):
                active_multiline = "caption"
                rest = s.split(":", 1)[1].strip()
                if rest:
                    caption_lines.append(rest)
            elif lower_s.startswith("hashtags:"):
                active_multiline = ""
                hashtags = s.split(":", 1)[1].strip()
            elif lower_s.startswith("dm automatico:") or lower_s.startswith("dm automático:"):
                active_multiline = ""
                dm_raw = s.split(":", 1)[1].strip()
            elif lower_s.startswith("respuesta publica:") or lower_s.startswith("respuesta pública:"):
                active_multiline = ""
                public_reply_text = s.split(":", 1)[1].strip()
            elif lower_s.startswith("mensaje dm:"):
                active_multiline = "dm_message"
                rest = s.split(":", 1)[1].strip()
                if rest:
                    dm_message_lines.append(rest)
            elif active_multiline == "caption":
                caption_lines.append(raw.rstrip())
            elif active_multiline == "dm_message":
                dm_message_lines.append(raw.rstrip())

        scheduled_dt = _parse_fecha_horario(fecha_raw, horario_raw, default_tz=default_tz)
        promote, budget, days = _parse_ads_field(ads_raw)
        has_cta, keyword, target_link = _parse_dm_field(dm_raw)

        entries.append(
            GuidelineEntry(
                header=header,
                post_category=cat,
                short_title=title,
                fecha_raw=fecha_raw,
                horario_raw=horario_raw,
                scheduled_dt=scheduled_dt,
                ads_raw=ads_raw,
                promote_in_ads=promote,
                ads_daily_budget_usd=budget,
                ads_duration_days=days,
                hook_title=hook_title,
                caption="\n".join(caption_lines).strip(),
                hashtags=hashtags,
                has_keyword_cta=has_cta,
                keyword=keyword,
                target_link=target_link,
                raw_block="\n".join(block_lines).strip(),
                dm_message="\n".join(dm_message_lines).strip(),
                public_reply_text=public_reply_text,
                is_marked_published=bool(_PUBLISHED_HEADER_TAG_RE.search(header)),
            )
        )

    return entries


def _compute_snapshot_fingerprint(snap: dict[str, Any]) -> str:
    payload = {
        "header_key": snap.get("header_key", ""),
        "fecha_raw": snap.get("fecha_raw", ""),
        "horario_raw": snap.get("horario_raw", ""),
        "ads_raw": snap.get("ads_raw", ""),
        "promote_in_ads": bool(snap.get("promote_in_ads", False)),
        "ads_daily_budget_usd": float(snap.get("ads_daily_budget_usd", 0.0)),
        "ads_duration_days": int(snap.get("ads_duration_days", 0)),
        "hook_title": snap.get("hook_title", ""),
        "caption": snap.get("caption", ""),
        "hashtags": snap.get("hashtags", ""),
        "has_keyword_cta": bool(snap.get("has_keyword_cta", False)),
        "keyword": snap.get("keyword", ""),
        "target_link": snap.get("target_link", ""),
        "dm_message": snap.get("dm_message", ""),
        "public_reply_text": snap.get("public_reply_text", ""),
        "is_marked_published": bool(snap.get("is_marked_published", False)),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def guideline_entry_snapshot(entry: GuidelineEntry) -> dict[str, Any]:
    """Build a normalized comparable snapshot for a `GuidelineEntry`."""
    header_clean = _strip_published_marker(entry.header)
    snap: dict[str, Any] = {
        "header": entry.header.strip(),
        "header_key": _normalize_match_text(header_clean),
        "short_title": entry.short_title.strip(),
        "fecha_raw": entry.fecha_raw.strip(),
        "horario_raw": entry.horario_raw.strip(),
        "scheduled_iso": entry.scheduled_dt.isoformat() if entry.scheduled_dt else "",
        "ads_raw": entry.ads_raw.strip(),
        "promote_in_ads": bool(entry.promote_in_ads),
        "ads_daily_budget_usd": float(entry.ads_daily_budget_usd),
        "ads_duration_days": int(entry.ads_duration_days),
        "hook_title": entry.hook_title.strip(),
        "caption": entry.caption.strip(),
        "hashtags": " ".join(entry.hashtags.split()),
        "has_keyword_cta": bool(entry.has_keyword_cta),
        "keyword": entry.keyword.strip().upper(),
        "target_link": entry.target_link.strip(),
        "dm_message": entry.dm_message.strip(),
        "public_reply_text": entry.public_reply_text.strip(),
        "is_marked_published": bool(entry.is_marked_published),
    }
    snap["fingerprint"] = _compute_snapshot_fingerprint(snap)
    return snap


def diff_guideline_snapshots(
    old_snap: dict[str, Any],
    new_snap: dict[str, Any],
) -> list[str]:
    """Return human-readable names of fields that changed between two guideline snapshots."""
    changed: list[str] = []
    if str(old_snap.get("fecha_raw", "")) != str(new_snap.get("fecha_raw", "")):
        changed.append("Fecha")
    if str(old_snap.get("horario_raw", "")) != str(new_snap.get("horario_raw", "")):
        changed.append("Horario")
    if (
        str(old_snap.get("ads_raw", "")) != str(new_snap.get("ads_raw", ""))
        or bool(old_snap.get("promote_in_ads")) != bool(new_snap.get("promote_in_ads"))
        or float(old_snap.get("ads_daily_budget_usd", 0.0))
        != float(new_snap.get("ads_daily_budget_usd", 0.0))
        or int(old_snap.get("ads_duration_days", 0))
        != int(new_snap.get("ads_duration_days", 0))
    ):
        changed.append("Meta Ads")
    if str(old_snap.get("hook_title", "")) != str(new_snap.get("hook_title", "")):
        changed.append("Título / Gancho")
    if str(old_snap.get("caption", "")) != str(new_snap.get("caption", "")):
        changed.append("Caption")
    if str(old_snap.get("hashtags", "")) != str(new_snap.get("hashtags", "")):
        changed.append("Hashtags")
    if (
        bool(old_snap.get("has_keyword_cta")) != bool(new_snap.get("has_keyword_cta"))
        or str(old_snap.get("keyword", "")) != str(new_snap.get("keyword", ""))
        or str(old_snap.get("target_link", "")) != str(new_snap.get("target_link", ""))
    ):
        changed.append("DM automático")
    if str(old_snap.get("dm_message", "")) != str(new_snap.get("dm_message", "")):
        changed.append("Mensaje DM")
    if str(old_snap.get("public_reply_text", "")) != str(new_snap.get("public_reply_text", "")):
        changed.append("Respuesta pública")
    if bool(old_snap.get("is_marked_published")) != bool(new_snap.get("is_marked_published")):
        changed.append("Estado [PUBLICADO]")
    return changed


def _stem_tokens(text: str) -> set[str]:
    norm = _normalize_match_text(text)
    norm = re.sub(r"^\d+[\.\-\s:]*", "", norm)
    norm = re.sub(r"\b(pro\s*tip|protip|historias?|story|stories|video|mp4|jpg|jpeg|png)\b", " ", norm)
    tokens = {tok for tok in re.findall(r"[a-z0-9]{3,}", norm)}
    return tokens


def _match_entry_to_drive_file(
    entry: GuidelineEntry,
    month_files: list[dict[str, Any]],
    recorded_files: dict[str, Any],
) -> dict[str, Any] | None:
    norm_header = _normalize_match_text(entry.header)
    for file_meta in month_files:
        fid = file_meta["id"]
        rec = recorded_files.get(fid, {}) if isinstance(recorded_files.get(fid), dict) else {}
        matched = _normalize_match_text(str(rec.get("matched_entry", "")))
        doc_header = _normalize_match_text(str(rec.get("doc_header", "")))
        if norm_header and (matched == norm_header or doc_header == norm_header):
            return file_meta

    norm_entry_title = _normalize_match_text(re.sub(r"^\s*\d{1,3}\.\s+", "", entry.short_title))
    if norm_entry_title:
        for file_meta in month_files:
            raw_name = str(file_meta.get("name", ""))
            stem = raw_name if file_meta.get("is_carousel") else Path(raw_name).stem
            clean_stem = re.sub(r"^\s*\d{1,3}\.\s+", "", stem)
            if _normalize_match_text(clean_stem) == norm_entry_title:
                return file_meta

    entry_tokens = _stem_tokens(entry.short_title)
    if not entry_tokens:
        return None

    best_file: dict[str, Any] | None = None
    best_score = 0.0
    for file_meta in month_files:
        stem = Path(str(file_meta.get("name", ""))).stem
        file_tokens = _stem_tokens(stem)
        if not file_tokens:
            continue
        overlap = len(entry_tokens & file_tokens)
        if overlap == 0:
            continue
        score = overlap / max(len(entry_tokens), len(file_tokens))
        if score > best_score and (overlap >= 1 and score >= 0.45):
            best_score = score
            best_file = file_meta
    return best_file


def _entry_matches_ig_post(
    entry: GuidelineEntry,
    ig_media_list: list[dict[str, Any]],
) -> bool:
    """Cross-check whether `entry` was already published using ONLY caption + hashtags (never hook_title)."""
    if not ig_media_list:
        return False

    caption_norm = _normalize_match_text(entry.caption)
    caption_probe = caption_norm[:80].strip() if len(caption_norm) >= 20 else ""
    # Strip #hashtags before counting caption words so repeated brand hashtags don't inflate overlap.
    caption_body_norm = _normalize_match_text(
        re.sub(r"#[\wáéíóúüñÁÉÍÓÚÜÑ]+", " ", entry.caption)
    )
    cap_words = set(re.findall(r"[a-z0-9]{4,}", caption_body_norm))
    entry_tags = {
        tag.lower()
        for tag in re.findall(r"#[\wáéíóúüñÁÉÍÓÚÜÑ]+", f"{entry.hashtags} {entry.caption}")
    }

    if not caption_norm and not entry_tags:
        return False

    for media in ig_media_list:
        ig_raw = str(media.get("caption", ""))
        ig_cap = _normalize_match_text(ig_raw)
        if not ig_cap:
            continue

        # 1. Exact or prefix normalized caption match
        if caption_probe and caption_probe in ig_cap:
            return True
        if 10 <= len(caption_norm) < 20 and caption_norm in ig_cap:
            return True

        ig_body_norm = _normalize_match_text(
            re.sub(r"#[\wáéíóúüñÁÉÍÓÚÜÑ]+", " ", ig_raw)
        )
        ig_words = set(re.findall(r"[a-z0-9]{4,}", ig_body_norm))
        cap_overlap = (
            (len(cap_words & ig_words) / len(cap_words))
            if cap_words
            else 0.0
        )

        # 2. High caption body word overlap
        if len(cap_words) >= 4 and cap_overlap >= 0.65:
            return True

        # 3. Hashtags + caption cross-check (requires strong body overlap so shared brand tags don't collide)
        if entry_tags:
            ig_tags = {
                tag.lower()
                for tag in re.findall(r"#[\wáéíóúüñÁÉÍÓÚÜÑ]+", ig_raw)
            }
            shared_tags = len(entry_tags & ig_tags)
            if shared_tags >= min(len(entry_tags), 3) and shared_tags >= 2:
                if not cap_words:
                    if shared_tags >= 3 or entry_tags == ig_tags:
                        return True
                elif cap_overlap >= 0.55:
                    return True
    return False


def inspect_guidelines(
    guidelines_text: str,
    month_files: list[dict[str, Any]],
    state_path: Path | str | None = None,
    recent_ig_media: list[dict[str, Any]] | None = None,
    active_scheduler_file_ids: set[str] | None = None,
    reference_now: datetime | None = None,
) -> list[UnpublishedGuidelineItem]:
    """Return every entry in `Pautas` with resolved Drive link, queue flag, and publication status."""
    now = reference_now or datetime.now(resolve_timezone())
    state = load_state(state_path)
    recorded_files: dict[str, Any] = state["files"]
    published_headers: dict[str, Any] = state.get("published_guideline_headers", {})
    published_headers_clean = {
        _normalize_match_text(_strip_published_marker(k)) for k in published_headers
    }
    active_ids = active_scheduler_file_ids or set()
    ig_posts = recent_ig_media or []

    entries = parse_guidelines_entries(guidelines_text, default_tz=now.tzinfo)
    items: list[UnpublishedGuidelineItem] = []

    for entry in entries:
        drive_file = _match_entry_to_drive_file(entry, month_files, recorded_files)
        local_status = "UNLINKED"
        has_active_job = False
        drive_app_status = ""
        drive_name_marked = False

        if drive_file is not None:
            fid = drive_file["id"]
            has_active_job = fid in active_ids
            rec = recorded_files.get(fid, {}) if isinstance(recorded_files.get(fid), dict) else {}
            local_status = str(rec.get("status", "IN_DRIVE")).upper()
            drive_app_status = str((drive_file.get("appProperties") or {}).get("status", "")).lower()
            drive_name_marked = bool(_PUBLISHED_HEADER_TAG_RE.search(str(drive_file.get("name", ""))))

        header_key = _normalize_match_text(_strip_published_marker(entry.header))
        is_published = False
        published_reason = ""
        if entry.is_marked_published:
            is_published = True
            published_reason = "Marcada [PUBLICADO] en Pautas"
        elif header_key in published_headers_clean or _normalize_match_text(entry.header) in published_headers:
            is_published = True
            published_reason = "Registrada como publicada en historial"
        elif local_status == "PUBLISHED":
            is_published = True
            published_reason = "Registrada como publicada en estado"
        elif local_status == "DISCARDED":
            is_published = True
            published_reason = "Marcada como descartada en estado"
        elif drive_app_status == "published":
            is_published = True
            published_reason = "Archivo marcado como publicado en Drive"
        elif drive_name_marked:
            is_published = True
            published_reason = "Nombre de archivo marcado [PUBLICADO]"
        elif _entry_matches_ig_post(entry, ig_posts):
            is_published = True
            published_reason = "Coincide con publicación activa en Instagram"

        is_overdue = bool(not is_published and entry.scheduled_dt is not None and entry.scheduled_dt < now)
        items.append(
            UnpublishedGuidelineItem(
                entry=entry,
                drive_file=drive_file,
                local_status=local_status,
                is_overdue=is_overdue,
                has_active_job=has_active_job,
                is_published=is_published,
                published_reason=published_reason,
            )
        )

    return items


def find_unpublished_guidelines(
    guidelines_text: str,
    month_files: list[dict[str, Any]],
    state_path: Path | str | None = None,
    recent_ig_media: list[dict[str, Any]] | None = None,
    active_scheduler_file_ids: set[str] | None = None,
    reference_now: datetime | None = None,
) -> list[UnpublishedGuidelineItem]:
    """Return `Pautas` entries that do not appear published yet in state, Drive, or Instagram."""
    return [
        item
        for item in inspect_guidelines(
            guidelines_text=guidelines_text,
            month_files=month_files,
            state_path=state_path,
            recent_ig_media=recent_ig_media,
            active_scheduler_file_ids=active_scheduler_file_ids,
            reference_now=reference_now,
        )
        if not item.is_published
    ]


def update_entry_in_monthly_doc(
    doc_id: str,
    target_header: str,
    new_entry_lines: list[str],
    credentials_path: Path | str | None = None,
    *,
    sort_chronologically: bool = True,
) -> str:
    """Replace an existing entry in `Pautas` and reposition it chronologically by `(Fecha, Horario)`."""
    norm_target = _normalize_match_text(target_header)
    new_dt = _parse_entry_lines_dt(new_entry_lines) if sort_chronologically else None

    try:
        docs_service = _get_docs_client(credentials_path)
        doc = _execute_with_retry(
            docs_service.documents().get(documentId=doc_id),
            f"docs_get_for_update({doc_id})",
        )
        doc_end_index, paragraphs, spans = _extract_doc_paragraphs_and_entries(doc)
        target_span = next(
            (s for s in spans if _normalize_match_text(s.header) == norm_target),
            None,
        )
        if target_span is None:
            raise DriveServiceError(
                f"No se encontró la pauta '{target_header}' en el documento {doc_id}."
            )

        start_index = target_span.start_index
        safe_end_index = min(target_span.end_index, max(start_index + 1, doc_end_index - 1))
        deleted_len = max(0, safe_end_index - start_index)

        remaining_spans = [s for s in spans if s is not target_span]
        next_span = (
            next(
                (s for s in remaining_spans if s.scheduled_dt is not None and s.scheduled_dt > new_dt),
                None,
            )
            if new_dt is not None
            else None
        )

        if not sort_chronologically or new_dt is None:
            raw_insert_index = start_index
            new_block = "\n".join(new_entry_lines) + "\n\n"
            entry_offset = 0
        elif next_span is not None:
            raw_insert_index = next_span.start_index
            new_block = "\n".join(new_entry_lines) + "\n\n"
            entry_offset = 0
        else:
            raw_insert_index = max(1, doc_end_index - 1)
            # Check whether the last remaining paragraph before doc end is non-empty
            last_remaining_text = ""
            for p_start, _, p_text in reversed(paragraphs):
                if start_index <= p_start < safe_end_index:
                    continue
                last_remaining_text = p_text
                break
            if remaining_spans and last_remaining_text:
                new_block = "\n" + "\n".join(new_entry_lines) + "\n"
                entry_offset = 1
            else:
                new_block = "\n".join(new_entry_lines) + "\n\n"
                entry_offset = 0

        insert_index = (
            raw_insert_index - deleted_len
            if raw_insert_index > start_index
            else raw_insert_index
        )

        requests: list[dict[str, Any]] = []
        if deleted_len > 0:
            requests.append(
                {
                    "deleteContentRange": {
                        "range": {
                            "startIndex": start_index,
                            "endIndex": safe_end_index,
                        }
                    }
                }
            )
        requests.append(
            {
                "insertText": {
                    "location": {"index": insert_index},
                    "text": new_block,
                }
            }
        )
        requests.extend(
            _build_entry_style_requests(
                entry_start=insert_index + entry_offset,
                entry_lines=new_entry_lines,
                bold_prefixes=_ENTRY_BOLD_PREFIXES,
                trailing_newlines=1,
            )
        )
        _execute_with_retry(
            docs_service.documents().batchUpdate(
                documentId=doc_id,
                body={"requests": requests},
            ),
            f"docs_update_entry({doc_id})",
        )
        logger.info(
            "Pauta '%s' actualizada en Google Doc %s mediante Google Docs API.",
            target_header,
            doc_id,
        )
        return "docs_api"
    except HttpError as docs_exc:
        if docs_exc.resp.status not in {403, 404}:
            raise DriveServiceError(
                f"Error de Google Docs API al actualizar '{target_header}' en {doc_id}: {docs_exc}"
            ) from docs_exc
        logger.warning(
            "Google Docs API no disponible (%s); usando respaldo Drive HTML para actualizar '%s'.",
            docs_exc.resp.status,
            target_header,
        )

    try:
        drive_service = _get_drive_client(credentials_path)
        html_bytes: bytes = _execute_with_retry(
            drive_service.files().export(fileId=doc_id, mimeType="text/html"),
            f"export_html_for_update({doc_id})",
        )
        current_html = html_bytes.decode("utf-8")

        p_matches = list(
            re.finditer(
                r"<(?:p|h[1-6])\b[^>]*>.*?</(?:p|h[1-6])>",
                current_html,
                flags=re.DOTALL | re.IGNORECASE,
            )
        )
        p_texts = [
            html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(0))).strip()
            for m in p_matches
        ]

        search_from = 0
        for idx, ptext in enumerate(p_texts):
            if re.match(r"^===\s*PAUTAS DEL MES\b", ptext, re.IGNORECASE):
                search_from = idx + 1
                break

        found_idx = None
        for idx in range(search_from, len(p_texts)):
            if _normalize_match_text(p_texts[idx]) == norm_target:
                found_idx = idx
                break

        if found_idx is None:
            raise DriveServiceError(
                f"No se encontró la pauta '{target_header}' en el HTML del documento {doc_id}."
            )

        end_idx = len(p_matches)
        for idx in range(found_idx + 1, len(p_texts)):
            if _match_entry_header(p_texts[idx]) is not None:
                end_idx = idx
                break

        replace_start = p_matches[found_idx].start()
        replace_end = p_matches[end_idx].start() if end_idx < len(p_matches) else p_matches[-1].end()
        replacement_html = _lines_to_html_paragraphs(
            new_entry_lines + [""],
            bold_prefixes=_ENTRY_BOLD_PREFIXES,
            entry_header_as_h3=True,
        )
        updated_html = current_html[:replace_start] + replacement_html + current_html[replace_end:]

        media = MediaInMemoryUpload(
            updated_html.encode("utf-8"),
            mimetype="text/html",
            resumable=False,
        )
        _execute_with_retry(
            drive_service.files().update(
                fileId=doc_id,
                media_body=media,
                fields="id, name",
                supportsAllDrives=True,
            ),
            f"drive_html_update_entry({doc_id})",
        )
        logger.info(
            "Pauta '%s' actualizada en Google Doc %s mediante respaldo Drive HTML.",
            target_header,
            doc_id,
        )
        return "drive_html_fallback"
    except HttpError as drive_exc:
        raise DriveServiceError(
            f"Error al actualizar '{target_header}' en Google Doc {doc_id}: {drive_exc}"
        ) from drive_exc


def mark_entry_published_in_monthly_doc(
    month_folder_id: str,
    target_header: str,
    credentials_path: Path | str | None = None,
) -> str:
    """Append ` [PUBLICADO]` to the target entry header inside the monthly `Pautas` Google Doc."""
    clean_target = _strip_published_marker(target_header)
    if not clean_target or not month_folder_id:
        return "skipped"

    doc_meta = get_monthly_doc_metadata(month_folder_id, credentials_path=credentials_path)
    if not doc_meta:
        return "no_doc"

    doc_id = str(doc_meta["id"])
    norm_target = _normalize_match_text(clean_target)

    try:
        docs_service = _get_docs_client(credentials_path)
        doc = _execute_with_retry(
            docs_service.documents().get(documentId=doc_id),
            f"docs_get_for_mark_pub({doc_id})",
        )
        content = doc.get("body", {}).get("content", [])

        paragraphs: list[tuple[int, int, str]] = []
        for elem in content:
            para = elem.get("paragraph")
            if not para:
                continue
            start_i = int(elem.get("startIndex", 0))
            end_i = int(elem.get("endIndex", 0))
            raw_text = "".join(
                el.get("textRun", {}).get("content", "")
                for el in para.get("elements", [])
            )
            paragraphs.append((start_i, end_i, raw_text))

        search_from = 0
        for idx, (_, _, raw_t) in enumerate(paragraphs):
            if re.match(r"^===\s*PAUTAS DEL MES\b", raw_t.strip(), re.IGNORECASE):
                search_from = idx + 1
                break

        found_para: tuple[int, int, str] | None = None
        for para_info in paragraphs[search_from:]:
            stripped = para_info[2].strip()
            if _normalize_match_text(_strip_published_marker(stripped)) == norm_target:
                found_para = para_info
                break

        if found_para is None:
            logger.debug("No se encontró '%s' en Doc %s para marcar [PUBLICADO].", clean_target, doc_id)
            return "not_found"

        start_i, end_i, raw_t = found_para
        if _PUBLISHED_HEADER_TAG_RE.search(raw_t):
            return "already_marked"

        insert_index = max(start_i, end_i - 1)
        _execute_with_retry(
            docs_service.documents().batchUpdate(
                documentId=doc_id,
                body={
                    "requests": [
                        {
                            "insertText": {
                                "location": {"index": insert_index},
                                "text": " [PUBLICADO]",
                            }
                        }
                    ]
                },
            ),
            f"docs_mark_published({doc_id})",
        )
        logger.info("Encabezado '%s [PUBLICADO]' marcado en Google Doc %s.", clean_target, doc_id)
        return "docs_api"
    except HttpError as docs_exc:
        if docs_exc.resp.status not in {403, 404}:
            raise DriveServiceError(
                f"Error marcando [PUBLICADO] en Doc {doc_id} para '{clean_target}': {docs_exc}"
            ) from docs_exc

    try:
        drive_service = _get_drive_client(credentials_path)
        html_bytes: bytes = _execute_with_retry(
            drive_service.files().export(fileId=doc_id, mimeType="text/html"),
            f"export_html_mark_pub({doc_id})",
        )
        current_html = html_bytes.decode("utf-8")
        p_matches = list(re.finditer(r"(<p\b[^>]*>)(.*?)(</p>)", current_html, flags=re.DOTALL | re.IGNORECASE))
        search_from = 0
        for idx, m in enumerate(p_matches):
            ptext = html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            if re.match(r"^===\s*PAUTAS DEL MES\b", ptext, re.IGNORECASE):
                search_from = idx + 1
                break

        target_match = None
        for m in p_matches[search_from:]:
            ptext = html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            if _normalize_match_text(_strip_published_marker(ptext)) == norm_target:
                target_match = m
                break

        if target_match is None:
            return "not_found"
        plain_hit = html_lib.unescape(re.sub(r"<[^>]+>", "", target_match.group(2))).strip()
        if _PUBLISHED_HEADER_TAG_RE.search(plain_hit):
            return "already_marked"

        insert_pos = target_match.end(2)
        updated_html = current_html[:insert_pos] + " [PUBLICADO]" + current_html[insert_pos:]
        media = MediaInMemoryUpload(updated_html.encode("utf-8"), mimetype="text/html", resumable=False)
        _execute_with_retry(
            drive_service.files().update(
                fileId=doc_id,
                media_body=media,
                fields="id, name",
                supportsAllDrives=True,
            ),
            f"drive_html_mark_pub({doc_id})",
        )
        logger.info("Encabezado '%s [PUBLICADO]' marcado vía respaldo HTML en Doc %s.", clean_target, doc_id)
        return "drive_html_fallback"
    except HttpError as drive_exc:
        raise DriveServiceError(
            f"Error marcando [PUBLICADO] en Doc {doc_id} vía Drive HTML: {drive_exc}"
        ) from drive_exc


def unmark_entry_published_in_monthly_doc(
    month_folder_id: str,
    target_header: str,
    credentials_path: Path | str | None = None,
) -> str:
    """Remove `[PUBLICADO]`/`[PUBLISHED]` from a target entry header in the monthly `Pautas` Doc."""
    clean_target = _strip_published_marker(target_header)
    if not clean_target or not month_folder_id:
        return "skipped"

    doc_meta = get_monthly_doc_metadata(month_folder_id, credentials_path=credentials_path)
    if not doc_meta:
        return "no_doc"

    doc_id = str(doc_meta["id"])
    norm_target = _normalize_match_text(clean_target)

    try:
        docs_service = _get_docs_client(credentials_path)
        doc = _execute_with_retry(
            docs_service.documents().get(documentId=doc_id),
            f"docs_get_for_unmark_pub({doc_id})",
        )
        content = doc.get("body", {}).get("content", [])
        paragraphs: list[tuple[int, int, str]] = []
        for elem in content:
            para = elem.get("paragraph")
            if not para:
                continue
            start_i = int(elem.get("startIndex", 0))
            end_i = int(elem.get("endIndex", 0))
            raw_text = "".join(
                el.get("textRun", {}).get("content", "")
                for el in para.get("elements", [])
            )
            paragraphs.append((start_i, end_i, raw_text))

        search_from = 0
        for idx, (_, _, raw_t) in enumerate(paragraphs):
            if re.match(r"^===\s*PAUTAS DEL MES\b", raw_t.strip(), re.IGNORECASE):
                search_from = idx + 1
                break

        found_para: tuple[int, int, str] | None = None
        for para_info in paragraphs[search_from:]:
            stripped = para_info[2].strip()
            if _normalize_match_text(_strip_published_marker(stripped)) == norm_target:
                found_para = para_info
                break

        if found_para is None:
            return "not_found"

        start_i, _, raw_t = found_para
        tag_match = _PUBLISHED_HEADER_TAG_RE.search(raw_t)
        if not tag_match:
            return "not_marked"

        max_text_end = start_i + _utf16_len(raw_t.rstrip("\r\n"))
        del_start = start_i + _utf16_len(raw_t[: tag_match.start()])
        del_end = min(start_i + _utf16_len(raw_t[: tag_match.end()]), max_text_end)
        if del_end <= del_start:
            return "not_marked"
        _execute_with_retry(
            docs_service.documents().batchUpdate(
                documentId=doc_id,
                body={
                    "requests": [
                        {
                            "deleteContentRange": {
                                "range": {
                                    "startIndex": del_start,
                                    "endIndex": del_end,
                                }
                            }
                        }
                    ]
                },
            ),
            f"docs_unmark_published({doc_id})",
        )
        logger.info("Marca [PUBLICADO] removida de '%s' en Google Doc %s.", clean_target, doc_id)
        return "docs_api"
    except HttpError as docs_exc:
        if docs_exc.resp.status not in {403, 404}:
            raise DriveServiceError(
                f"Error removiendo [PUBLICADO] en Doc {doc_id} para '{clean_target}': {docs_exc}"
            ) from docs_exc

    try:
        drive_service = _get_drive_client(credentials_path)
        html_bytes: bytes = _execute_with_retry(
            drive_service.files().export(fileId=doc_id, mimeType="text/html"),
            f"export_html_unmark_pub({doc_id})",
        )
        current_html = html_bytes.decode("utf-8")
        p_matches = list(re.finditer(r"(<p\b[^>]*>)(.*?)(</p>)", current_html, flags=re.DOTALL | re.IGNORECASE))
        search_from = 0
        for idx, m in enumerate(p_matches):
            ptext = html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            if re.match(r"^===\s*PAUTAS DEL MES\b", ptext, re.IGNORECASE):
                search_from = idx + 1
                break

        target_match = None
        for m in p_matches[search_from:]:
            ptext = html_lib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            if _normalize_match_text(_strip_published_marker(ptext)) == norm_target:
                target_match = m
                break

        if target_match is None:
            return "not_found"
        cleaned_inner = _PUBLISHED_HEADER_TAG_RE.sub("", target_match.group(2))
        if cleaned_inner == target_match.group(2):
            return "not_marked"

        updated_html = current_html[: target_match.start(2)] + cleaned_inner + current_html[target_match.end(2) :]
        media = MediaInMemoryUpload(updated_html.encode("utf-8"), mimetype="text/html", resumable=False)
        _execute_with_retry(
            drive_service.files().update(
                fileId=doc_id,
                media_body=media,
                fields="id, name",
                supportsAllDrives=True,
            ),
            f"drive_html_unmark_pub({doc_id})",
        )
        return "drive_html_fallback"
    except HttpError as drive_exc:
        raise DriveServiceError(
            f"Error removiendo [PUBLICADO] en Doc {doc_id} vía Drive HTML: {drive_exc}"
        ) from drive_exc


def _strip_entry_prefix_for_reseq(header: str) -> str:
    clean = _strip_published_marker(header)
    clean = re.sub(r"^\s*\[Sin\s+archivo\]\s+", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"^\s*(?:Pro\s*Tip\s+\d+\s*:|Historia\s+\d+\s*:)\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"^\s*\d{1,3}\.\s+", "", clean)
    return clean.strip() or _strip_published_marker(header)


def resequence_month_guidelines_and_drive(
    month_folder_id: str,
    credentials_path: Path | str | None = None,
    state_path: Path | str | None = None,
) -> dict[str, Any]:
    """Sort `Pautas` chronologically, unify `01..NN` numbering in Doc and `Publicaciones/`, and sync state."""
    doc_meta = get_monthly_doc_metadata(month_folder_id, credentials_path=credentials_path)
    if not doc_meta:
        return {"doc_updated": False, "drive_renames": [], "header_map": {}}

    doc_id = str(doc_meta["id"])
    guidelines_text = get_guidelines_text(doc_id, credentials_path=credentials_path)
    entries = parse_guidelines_entries(guidelines_text)
    if not entries:
        return {"doc_updated": False, "drive_renames": [], "header_map": {}}

    month_files = list_month_media_files(month_folder_id, credentials_path=credentials_path)
    state = load_state(state_path)
    recorded_files = state.get("files", {}) if isinstance(state.get("files"), dict) else {}

    indexed_entries = list(enumerate(entries))
    sorted_entries = sorted(
        indexed_entries,
        key=lambda pair: (
            pair[1].scheduled_dt or datetime.max.replace(tzinfo=timezone.utc),
            pair[0],
        ),
    )

    used_file_ids: set[str] = set()
    plan: list[dict[str, Any]] = []
    header_map: dict[str, str] = {}
    doc_changed = [idx for idx, _ in sorted_entries] != [idx for idx, _ in indexed_entries]

    seq_num = 0
    for _, entry in sorted_entries:
        available_files = [f for f in month_files if str(f.get("id", "")) not in used_file_ids]
        matched_file = _match_entry_to_drive_file(entry, available_files, recorded_files)
        target_drive_name = ""
        fid = ""
        pub_suffix = " [PUBLICADO]" if entry.is_marked_published else ""

        if matched_file is not None:
            seq_num += 1
            fid = str(matched_file.get("id", ""))
            used_file_ids.add(fid)
            current_drive_name = str(matched_file.get("name", ""))
            unnumbered_drive = re.sub(r"^\s*\d{1,3}\.\s+", "", current_drive_name).strip() or current_drive_name
            target_drive_name = f"{seq_num:02d}. {unnumbered_drive}"
            if matched_file.get("is_carousel"):
                base_doc_name = unnumbered_drive
            else:
                suffix = Path(unnumbered_drive).suffix
                if suffix and suffix.lower() in SUPPORTED_EXTENSIONS:
                    base_doc_name = unnumbered_drive[: -len(suffix)].strip() or unnumbered_drive
                else:
                    base_doc_name = Path(unnumbered_drive).stem.strip() or unnumbered_drive
            new_header = f"{seq_num:02d}. {base_doc_name}{pub_suffix}"
        else:
            # Entries whose file was deleted from Drive do NOT consume a sequence number,
            # preventing gaps (01 -> 03) in both Publicaciones/ and Pautas.
            current_drive_name = ""
            base_doc_name = _strip_entry_prefix_for_reseq(entry.header)
            new_header = f"[Sin archivo] {base_doc_name}{pub_suffix}"
        if new_header != entry.header:
            doc_changed = True
        old_clean = _strip_published_marker(entry.header)
        new_clean = _strip_published_marker(new_header)
        header_map[old_clean] = new_clean

        raw_lines = entry.raw_block.splitlines()
        new_lines = [new_header, *raw_lines[1:]] if raw_lines else [new_header]
        plan.append(
            {
                "entry": entry,
                "new_header": new_header,
                "new_lines": new_lines,
                "file_id": fid,
                "current_drive_name": current_drive_name,
                "target_drive_name": target_drive_name,
            }
        )

    doc_updated = False
    if doc_changed:
        docs_service = _get_docs_client(credentials_path)
        doc = _execute_with_retry(
            docs_service.documents().get(documentId=doc_id),
            f"docs_get_for_resequence({doc_id})",
        )
        doc_end_index, _, spans = _extract_doc_paragraphs_and_entries(doc)
        if spans:
            del_start = spans[0].start_index
            del_end = max(del_start, doc_end_index - 1)
            requests: list[dict[str, Any]] = []
            if del_end > del_start:
                requests.append(
                    {
                        "deleteContentRange": {
                            "range": {"startIndex": del_start, "endIndex": del_end}
                        }
                    }
                )
            cursor = del_start
            for idx_item, item in enumerate(plan):
                item_lines: list[str] = item["new_lines"]
                trailing = "\n" if idx_item == len(plan) - 1 else "\n\n"
                block_text = "\n".join(item_lines) + trailing
                requests.append(
                    {
                        "insertText": {
                            "location": {"index": cursor},
                            "text": block_text,
                        }
                    }
                )
                requests.extend(
                    _build_entry_style_requests(
                        entry_start=cursor,
                        entry_lines=item_lines,
                        bold_prefixes=_ENTRY_BOLD_PREFIXES,
                        trailing_newlines=1 if idx_item == len(plan) - 1 else 2,
                    )
                )
                cursor += _utf16_len(block_text)

            _execute_with_retry(
                docs_service.documents().batchUpdate(
                    documentId=doc_id,
                    body={"requests": requests},
                ),
                f"docs_resequence({doc_id})",
            )
            doc_updated = True

    drive_renames: list[tuple[str, str, str]] = []
    for item in plan:
        fid = str(item["file_id"])
        curr_name = str(item["current_drive_name"])
        tgt_name = str(item["target_drive_name"])
        if fid and tgt_name and curr_name != tgt_name:
            final_name = rename_drive_file(fid, tgt_name, credentials_path=credentials_path)
            drive_renames.append((fid, curr_name, final_name))

    if doc_updated or drive_renames:
        try:
            refreshed_text = get_guidelines_text(doc_id, credentials_path=credentials_path)
            refreshed_entries = parse_guidelines_entries(refreshed_text)
            if refreshed_entries:
                save_guideline_month_snapshot(month_folder_id, refreshed_entries, state_path=state_path)
        except Exception as snap_exc:
            logger.debug("No se pudo refrescar snapshot tras resecuenciar %s: %s", month_folder_id, snap_exc)

    if plan:
        path = _get_state_path(state_path)
        with _STATE_LOCK:
            try:
                st = _read_state_unlocked(path)
            except DriveServiceError:
                st = _empty_state()
            state_dirty = False
            norm_old_to_new = {_normalize_match_text(k): v for k, v in header_map.items()}
            for item in plan:
                fid = str(item["file_id"])
                if not fid or fid not in st["files"]:
                    continue
                rec = st["files"][fid]
                target_dname = str(item["target_drive_name"] or "")
                if target_dname and rec.get("name") != target_dname:
                    rec["name"] = target_dname
                    state_dirty = True
                clean_new_hdr = _strip_published_marker(str(item["new_header"]))
                if rec.get("doc_header") and rec.get("doc_header") != clean_new_hdr:
                    rec["doc_header"] = clean_new_hdr
                    state_dirty = True
                if rec.get("matched_entry") and rec.get("matched_entry") != clean_new_hdr:
                    rec["matched_entry"] = clean_new_hdr
                    state_dirty = True
            for pub_key in list(st.get("published_guideline_headers", {}).keys()):
                if pub_key in norm_old_to_new:
                    new_clean = norm_old_to_new[pub_key]
                    new_pub_key = _normalize_match_text(new_clean)
                    if new_pub_key != pub_key:
                        entry_meta = st["published_guideline_headers"].pop(pub_key)
                        entry_meta["header"] = new_clean
                        st["published_guideline_headers"][new_pub_key] = entry_meta
                        state_dirty = True
            for pid, payload in list(st.get("scheduled_sessions", {}).items()):
                if not isinstance(payload, dict):
                    continue
                fmeta = payload.get("file_metadata") or {}
                sfid = str(fmeta.get("id", ""))
                matched_plan = next((p for p in plan if p["file_id"] == sfid), None)
                if matched_plan is not None:
                    target_dname = str(matched_plan["target_drive_name"] or "")
                    if target_dname and fmeta.get("name") != target_dname:
                        fmeta["name"] = target_dname
                        state_dirty = True
                    clean_new_hdr = _strip_published_marker(str(matched_plan["new_header"]))
                    if payload.get("doc_header") != clean_new_hdr:
                        payload["doc_header"] = clean_new_hdr
                        state_dirty = True
                    if payload.get("existing_doc_header") != clean_new_hdr:
                        payload["existing_doc_header"] = clean_new_hdr
                        state_dirty = True
            if state_dirty:
                _save_state_unlocked(st, path)

    return {
        "doc_updated": doc_updated,
        "drive_renames": drive_renames,
        "header_map": header_map,
    }


def list_month_weeks(year: int, month: int) -> list[tuple[int, int]]:
    """Return `[(start_day, end_day), ...]` for Sunday-closing weeks in `year/month`."""
    days_in_month = calendar.monthrange(year, month)[1]
    weeks: list[tuple[int, int]] = []
    start_day = 1
    for day in range(1, days_in_month + 1):
        wd = datetime(year, month, day).weekday()
        if wd == 6 and not (day == 1):
            weeks.append((start_day, day))
            start_day = day + 1
    if start_day <= days_in_month:
        weeks.append((start_day, days_in_month))
    return weeks


def compute_month_week_info(reference_dt: datetime) -> tuple[int, datetime, datetime]:
    """Compute `(week_number, week_start_dt, week_end_dt)` within the month of `reference_dt`.

    Weeks close on Sunday (`weekday() == 6`). If the 1st of the month is Sunday, it is
    grouped into Week 1 along with the following Mon-Sun so Week 1 is never a single day.
    """
    year = reference_dt.year
    month = reference_dt.month
    tz = reference_dt.tzinfo
    weeks = list_month_weeks(year, month)

    target_day = reference_dt.day
    for idx, (s_day, e_day) in enumerate(weeks, start=1):
        if s_day <= target_day <= e_day:
            start_dt = datetime(year, month, s_day, 0, 0, 0, tzinfo=tz)
            end_dt = datetime(year, month, e_day, 23, 59, 59, tzinfo=tz)
            return idx, start_dt, end_dt

    return 1, reference_dt, reference_dt


def is_last_weekly_report_of_month(reference_dt: datetime) -> bool:
    """Return True when `reference_dt` falls in the final Sunday-closing week of its month."""
    _, _, week_end = compute_month_week_info(reference_dt)
    days_in_month = calendar.monthrange(reference_dt.year, reference_dt.month)[1]
    return (days_in_month - week_end.day) < 7


def resolve_metrics_reference_dt(
    raw_args: list[str],
    now: datetime,
) -> tuple[datetime, str]:
    """Resolve optional `/metricas` arguments into `(reference_dt, period_label)`.

    Supports:
    - no arguments -> current week (`now`)
    - `anterior` / `pasada` / `prev` -> previous week (even across month boundaries)
    - `semana N` / `N` [optional `YYYY-MM` or `MM/YYYY`] -> week N of month
    - `YYYY-MM-DD` / `DD/MM/YYYY` -> week containing that date
    """
    cleaned = [a.strip() for a in raw_args if a and a.strip()]
    if not cleaned:
        w_num, w_start, w_end = compute_month_week_info(now)
        return now, f"Semana {w_num} ({w_start.strftime('%d/%m')} al {w_end.strftime('%d/%m')})"

    joined = " ".join(cleaned).strip().lower()
    if joined in {"anterior", "pasada", "prev", "previous", "ultima", "última"}:
        _, week_start, _ = compute_month_week_info(now)
        target_dt = (week_start - timedelta(days=1)).replace(
            hour=20, minute=0, second=0, microsecond=0
        )
        w_num, w_start, w_end = compute_month_week_info(target_dt)
        return target_dt, f"Semana {w_num} ({w_start.strftime('%d/%m')} al {w_end.strftime('%d/%m')})"

    date_match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", joined)
    if date_match:
        y, m, d = int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3))
        target_dt = datetime(y, m, d, 20, 0, 0, tzinfo=now.tzinfo)
        w_num, w_start, w_end = compute_month_week_info(target_dt)
        return target_dt, f"Semana {w_num} ({w_start.strftime('%d/%m')} al {w_end.strftime('%d/%m')})"

    dmy_match = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", joined)
    if dmy_match:
        d, m, y = int(dmy_match.group(1)), int(dmy_match.group(2)), int(dmy_match.group(3))
        target_dt = datetime(y, m, d, 20, 0, 0, tzinfo=now.tzinfo)
        w_num, w_start, w_end = compute_month_week_info(target_dt)
        return target_dt, f"Semana {w_num} ({w_start.strftime('%d/%m')} al {w_end.strftime('%d/%m')})"

    week_match = re.fullmatch(
        r"(?:semana\s*|s)?(\d{1,2})(?:\s+(?:(\d{4})-(\d{1,2})|(\d{1,2})[/-](\d{4})))?",
        joined,
    )
    if week_match:
        week_idx = int(week_match.group(1))
        if week_match.group(2) and week_match.group(3):
            target_year, target_month = int(week_match.group(2)), int(week_match.group(3))
        elif week_match.group(4) and week_match.group(5):
            target_month, target_year = int(week_match.group(4)), int(week_match.group(5))
        else:
            target_year, target_month = now.year, now.month

        if not (1 <= target_month <= 12):
            raise ValueError(f"Mes inválido: {target_month}.")
        weeks = list_month_weeks(target_year, target_month)
        if not (1 <= week_idx <= len(weeks)):
            raise ValueError(
                f"{target_year}/{target_month:02d} solo tiene semanas del 1 al {len(weeks)}."
            )
        s_day, e_day = weeks[week_idx - 1]
        target_dt = datetime(target_year, target_month, e_day, 20, 0, 0, tzinfo=now.tzinfo)
        return target_dt, f"Semana {week_idx} ({s_day:02d}/{target_month:02d} al {e_day:02d}/{target_month:02d})"

    raise ValueError(f"Formato no reconocido: '{' '.join(cleaned)}'.")


def _find_or_create_subfolder_ci(
    service: Resource,
    parent_id: str,
    candidate_names: set[str],
    default_name: str,
) -> tuple[str, bool]:
    query = (
        f"'{parent_id}' in parents "
        f"and mimeType = '{GOOGLE_FOLDER_MIME_TYPE}' "
        "and trashed = false"
    )
    response = _execute_with_retry(
        service.files().list(
            q=query,
            spaces="drive",
            corpora="allDrives",
            fields="files(id, name)",
            pageSize=100,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ),
        f"list_subfolders_ci({parent_id})",
    )
    norm_candidates = {_normalize_match_text(c) for c in candidate_names}
    for folder in response.get("files", []):
        if _normalize_match_text(str(folder.get("name", ""))) in norm_candidates:
            return str(folder["id"]), False

    new_id = _create_subfolder(service, parent_id, default_name)
    return new_id, True


def ensure_statistics_folder(
    month_folder_id: str,
    credentials_path: Path | str | None = None,
) -> tuple[str, bool]:
    """Find or create the `Estadística(s)` subfolder inside `month_folder_id`."""
    try:
        service = _get_drive_client(credentials_path)
        return _find_or_create_subfolder_ci(
            service=service,
            parent_id=month_folder_id,
            candidate_names={"estadistica", "estadisticas"},
            default_name="Estadísticas",
        )
    except HttpError as exc:
        raise DriveServiceError(
            f"Error resolviendo carpeta de Estadísticas en {month_folder_id}: {exc}"
        ) from exc


def ensure_statistics_week_folder(
    month_folder_id: str,
    week_num: int,
    credentials_path: Path | str | None = None,
) -> tuple[str, str, bool]:
    """Ensure `Estadísticas/Semana {week_num}` exists inside `month_folder_id`."""
    try:
        service = _get_drive_client(credentials_path)
        stats_id, stats_created = _find_or_create_subfolder_ci(
            service=service,
            parent_id=month_folder_id,
            candidate_names={"estadistica", "estadisticas"},
            default_name="Estadísticas",
        )
        week_label = f"Semana {week_num}"
        week_id, week_created = _find_or_create_subfolder_ci(
            service=service,
            parent_id=stats_id,
            candidate_names={week_label, f"semana{week_num}"},
            default_name=week_label,
        )
        return stats_id, week_id, (stats_created or week_created)
    except HttpError as exc:
        raise DriveServiceError(
            f"Error resolviendo carpeta Semana {week_num} de Estadísticas en {month_folder_id}: {exc}"
        ) from exc


def _find_doc_by_title_ci(
    service: Resource,
    folder_id: str,
    doc_title: str,
) -> str | None:
    query = (
        f"'{folder_id}' in parents "
        f"and mimeType = '{GOOGLE_DOC_MIME_TYPE}' "
        "and trashed = false"
    )
    response = _execute_with_retry(
        service.files().list(
            q=query,
            spaces="drive",
            corpora="allDrives",
            fields="files(id, name)",
            pageSize=50,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ),
        f"find_doc_ci({folder_id})",
    )
    target_norm = _normalize_match_text(doc_title)
    for item in response.get("files", []):
        if _normalize_match_text(str(item.get("name", ""))) == target_norm:
            return str(item["id"])
    return None


def _replace_google_doc_text_via_docs_api(
    doc_id: str,
    plain_text_content: str,
    credentials_path: Path | str | None = None,
) -> None:
    docs_service = _get_docs_client(credentials_path)
    doc = _execute_with_retry(
        docs_service.documents().get(documentId=doc_id),
        f"docs_get_replace({doc_id})",
    )
    content = doc.get("body", {}).get("content", [])
    doc_end_index = content[-1].get("endIndex", 1) if content else 1
    requests: list[dict[str, Any]] = []
    if doc_end_index > 2:
        requests.append(
            {
                "deleteContentRange": {
                    "range": {
                        "startIndex": 1,
                        "endIndex": doc_end_index - 1,
                    }
                }
            }
        )
    if plain_text_content:
        requests.append(
            {
                "insertText": {
                    "location": {"index": 1},
                    "text": plain_text_content,
                }
            }
        )
    if requests:
        _execute_with_retry(
            docs_service.documents().batchUpdate(
                documentId=doc_id,
                body={"requests": requests},
            ),
            f"docs_replace_all({doc_id})",
        )


def create_or_update_google_doc(
    folder_id: str,
    doc_title: str,
    plain_text_content: str,
    bold_prefixes: tuple[str, ...] = (),
    credentials_path: Path | str | None = None,
) -> tuple[str, bool]:
    """Create a Google Doc in `folder_id` or overwrite an existing one with the same title."""
    lines = plain_text_content.splitlines()
    body_html = _lines_to_html_paragraphs(lines, bold_prefixes=bold_prefixes)
    full_html = f"<html><body>{body_html}</body></html>"

    try:
        service = _get_drive_client(credentials_path)
        existing_id = _find_doc_by_title_ci(service, folder_id, doc_title)
        media = MediaInMemoryUpload(
            full_html.encode("utf-8"),
            mimetype="text/html",
            resumable=False,
        )
        if existing_id:
            try:
                _execute_with_retry(
                    service.files().update(
                        fileId=existing_id,
                        media_body=media,
                        fields="id, name",
                        supportsAllDrives=True,
                    ),
                    f"update_google_doc({existing_id})",
                )
            except HttpError as update_exc:
                if getattr(getattr(update_exc, "resp", None), "status", None) not in {403, 404}:
                    raise
                logger.warning(
                    "Drive HTML update rechazado (%s) para doc %s; usando Google Docs API.",
                    update_exc.resp.status,
                    existing_id,
                )
                _replace_google_doc_text_via_docs_api(
                    existing_id,
                    plain_text_content,
                    credentials_path=credentials_path,
                )
            logger.info("Documento '%s' actualizado en Drive (id=%s).", doc_title, existing_id)
            return existing_id, False

        created = _execute_with_retry(
            service.files().create(
                body={
                    "name": doc_title,
                    "mimeType": GOOGLE_DOC_MIME_TYPE,
                    "parents": [folder_id],
                },
                media_body=media,
                fields="id, name",
                supportsAllDrives=True,
            ),
            f"create_google_doc({doc_title})",
        )
        new_id = str(created["id"])
        logger.info("Documento '%s' creado en Drive (id=%s, folder=%s).", doc_title, new_id, folder_id)
        return new_id, True
    except HttpError as exc:
        if _is_storage_quota_error(exc):
            sa_email = ""
            try:
                sa_email = _get_service_account_email(_resolve_credentials_path(credentials_path))
            except Exception:
                pass
            raise DriveStorageQuotaError(
                _format_storage_quota_message(doc_title, folder_id, sa_email)
            ) from exc
        raise DriveServiceError(
            f"Error creando/actualizando documento '{doc_title}' en carpeta {folder_id}: {exc}"
        ) from exc


def append_or_create_scripts_doc(
    month_folder_id: str,
    script_lines: list[str],
    doc_title: str = "Guiones",
    credentials_path: Path | str | None = None,
) -> tuple[str, bool]:
    """Append a generated script block to `Guiones` in `month_folder_id` (creating it if needed)."""
    script_bold_prefixes = (
        "Fecha:",
        "Formato:",
        "Gancho (0-3s):",
        "Desarrollo (3-45s):",
        "Cierre y CTA (45-60s):",
        "Notas de grabación:",
        "Caption:",
        "Hashtags:",
    )
    try:
        service = _get_drive_client(credentials_path)
        existing_id = _find_doc_by_title_ci(service, month_folder_id, doc_title)
        if existing_id:
            append_entry_to_monthly_doc(
                doc_id=existing_id,
                entry_lines=script_lines,
                credentials_path=credentials_path,
                bold_prefixes=script_bold_prefixes,
                sort_chronologically=False,
            )
            return existing_id, False

        header_text = (
            "BANCO DE GUIONES DE GRABACIÓN - @NELHEALTHCOACH\n\n"
            + "\n".join(script_lines)
            + "\n"
        )
        return create_or_update_google_doc(
            folder_id=month_folder_id,
            doc_title=doc_title,
            plain_text_content=header_text,
            bold_prefixes=script_bold_prefixes,
            credentials_path=credentials_path,
        )
    except HttpError as exc:
        raise DriveServiceError(
            f"Error guardando guion en '{doc_title}' (folder={month_folder_id}): {exc}"
        ) from exc


def _list_week_subfolders(service: Resource, stats_folder_id: str) -> list[tuple[int, str, str]]:
    """Return sorted `[(week_num, folder_id, folder_name), ...]` inside an `Estadísticas` folder."""
    query = (
        f"'{stats_folder_id}' in parents "
        f"and mimeType = '{GOOGLE_FOLDER_MIME_TYPE}' "
        "and trashed = false"
    )
    response = _execute_with_retry(
        service.files().list(
            q=query,
            spaces="drive",
            corpora="allDrives",
            fields="files(id, name)",
            pageSize=50,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ),
        f"list_week_subfolders({stats_folder_id})",
    )
    weeks: list[tuple[int, str, str]] = []
    for folder in response.get("files", []):
        fname = str(folder.get("name", "")).strip()
        m = re.search(r"semana\s*(\d+)", fname, flags=re.IGNORECASE)
        if m:
            weeks.append((int(m.group(1)), str(folder["id"]), fname))
    weeks.sort(key=lambda item: item[0])
    return weeks


DOCX_MIME_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PDF_MIME_TYPE = "application/pdf"


def _extract_docx_text(raw_bytes: bytes) -> str:
    """Extract readable paragraph text from a `.docx` file in memory."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        xml_data = zf.read("word/document.xml")
    root = ET.fromstring(xml_data)
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    lines: list[str] = []
    for paragraph in root.iter(f"{ns}p"):
        text = "".join(node.text or "" for node in paragraph.iter(f"{ns}t")).strip()
        if text:
            lines.append(text)
    return "\n".join(lines).strip()


def _extract_pdf_text(raw_bytes: bytes) -> str:
    """Extract text from PDF bytes using `pypdf` when available, with `pdftotext` fallback."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(raw_bytes))
        pages_text = [(page.extract_text() or "").strip() for page in reader.pages]
        joined = "\n\n".join(p for p in pages_text if p).strip()
        if joined:
            return joined
    except Exception as pypdf_exc:
        logger.debug("Extracción PDF con pypdf omitida/fallida: %s", pypdf_exc)

    pdftotext_bin = shutil.which("pdftotext")
    if pdftotext_bin:
        proc = subprocess.run(
            [pdftotext_bin, "-", "-"],
            input=raw_bytes,
            capture_output=True,
            check=False,
            timeout=30,
        )
        if proc.returncode == 0:
            return proc.stdout.decode("utf-8", errors="replace").strip()

    return ""


def _read_reports_in_week_folder(
    service: Resource,
    week_folder_id: str,
    period_label: str,
    credentials_path: Path | str | None = None,
) -> list[dict[str, str]]:
    """Export text of Google Docs, text, `.docx`, and `.pdf` reports inside one `Semana N` folder."""
    query = f"'{week_folder_id}' in parents and trashed = false"
    response = _execute_with_retry(
        service.files().list(
            q=query,
            spaces="drive",
            corpora="allDrives",
            fields="files(id, name, mimeType, modifiedTime)",
            orderBy="modifiedTime desc",
            pageSize=30,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ),
        f"list_week_reports({week_folder_id})",
    )
    reports: list[dict[str, str]] = []
    for item in response.get("files", []):
        mime_type = str(item.get("mimeType", "")).lower()
        name = str(item.get("name", ""))
        lower_name = name.lower()
        is_doc = mime_type == GOOGLE_DOC_MIME_TYPE
        is_text = mime_type.startswith("text/") or lower_name.endswith((".txt", ".md"))
        is_docx = mime_type == DOCX_MIME_TYPE or lower_name.endswith(".docx")
        is_pdf = mime_type == PDF_MIME_TYPE or lower_name.endswith(".pdf")
        if not (is_doc or is_text or is_docx or is_pdf):
            continue
        try:
            file_id = str(item["id"])
            if is_doc or is_text:
                text = get_guidelines_text(file_id, credentials_path=credentials_path)
            else:
                raw_bytes: bytes = _execute_with_retry(
                    service.files().get_media(fileId=file_id, supportsAllDrives=True),
                    f"download_week_report({file_id})",
                )
                text = _extract_docx_text(raw_bytes) if is_docx else _extract_pdf_text(raw_bytes)
            if text.strip():
                reports.append(
                    {
                        "label": period_label,
                        "title": name,
                        "text": text.strip(),
                    }
                )
            else:
                logger.warning("Informe previo '%s' (%s) no produjo texto legible.", name, file_id)
        except Exception as exc:
            logger.warning("No se pudo leer informe '%s' (%s): %s", name, item.get("id"), exc)
    return reports


def collect_previous_weekly_reports(
    root_folder_id: str,
    month_folder_id: str,
    year_str: str,
    month_str: str,
    current_week_num: int,
    credentials_path: Path | str | None = None,
) -> list[dict[str, str]]:
    """Collect prior weekly reports for structure reference, 7-day comparison, and monthly rollover.

    - For week >= 2: reads earlier `Semana N` reports from the current month (`1..current_week_num-1`).
    - For week == 1 (or if no prior weeks exist in current month): looks up the previous month's
      `Estadísticas` folder and reads its final week report (e.g., Semana 4 with monthly summary).
    """
    collected: list[dict[str, str]] = []
    try:
        service = _get_drive_client(credentials_path)
        stats_query = (
            f"'{month_folder_id}' in parents "
            f"and mimeType = '{GOOGLE_FOLDER_MIME_TYPE}' "
            "and trashed = false"
        )
        stats_resp = _execute_with_retry(
            service.files().list(
                q=stats_query,
                spaces="drive",
                corpora="allDrives",
                fields="files(id, name)",
                pageSize=50,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ),
            f"find_stats_folder({month_folder_id})",
        )
        stats_folder = next(
            (
                f
                for f in stats_resp.get("files", [])
                if _normalize_match_text(str(f.get("name", ""))) in {"estadistica", "estadisticas"}
            ),
            None,
        )
        if stats_folder:
            week_folders = _list_week_subfolders(service, str(stats_folder["id"]))
            for w_num, w_id, w_name in week_folders:
                if w_num < current_week_num:
                    collected.extend(
                        _read_reports_in_week_folder(
                            service,
                            w_id,
                            f"{month_str}/{year_str} - {w_name}",
                            credentials_path=credentials_path,
                        )
                    )

        if current_week_num <= 1 or not collected:
            year = int(year_str)
            month = int(month_str)
            for _ in range(3):
                month -= 1
                if month < 1:
                    month = 12
                    year -= 1
                prev_year_id = _find_subfolder_id(service, root_folder_id, str(year))
                if not prev_year_id:
                    continue
                prev_month_id = _find_subfolder_id(service, prev_year_id, f"{month:02d}")
                if not prev_month_id:
                    continue
                prev_stats_resp = _execute_with_retry(
                    service.files().list(
                        q=(
                            f"'{prev_month_id}' in parents "
                            f"and mimeType = '{GOOGLE_FOLDER_MIME_TYPE}' "
                            "and trashed = false"
                        ),
                        spaces="drive",
                        corpora="allDrives",
                        fields="files(id, name)",
                        pageSize=50,
                        supportsAllDrives=True,
                        includeItemsFromAllDrives=True,
                    ),
                    f"find_prev_stats({year}/{month:02d})",
                )
                prev_stats = next(
                    (
                        f
                        for f in prev_stats_resp.get("files", [])
                        if _normalize_match_text(str(f.get("name", ""))) in {"estadistica", "estadisticas"}
                    ),
                    None,
                )
                if not prev_stats:
                    continue
                prev_weeks = _list_week_subfolders(service, str(prev_stats["id"]))
                if not prev_weeks:
                    continue
                # Walk backwards from the final week (e.g. Semana 4 with monthly summary) until a report doc is found
                for _, last_w_id, last_w_name in reversed(prev_weeks):
                    prev_reports = _read_reports_in_week_folder(
                        service,
                        last_w_id,
                        f"{month:02d}/{year} - {last_w_name} (cierre mes anterior)",
                        credentials_path=credentials_path,
                    )
                    if prev_reports:
                        collected.extend(prev_reports)
                        break
                if collected:
                    break
    except Exception as exc:
        logger.warning("No se pudieron leer informes semanales previos: %s", exc)

    return collected


@dataclass(frozen=True, slots=True)
class ResourceSyncResult:
    """Result of scanning the `Guías PDF y recursos` Google Drive folder."""

    folder_id: str
    folder_name: str
    folder_created: bool
    newly_added: list[dict[str, Any]]
    total_resources: int


def resolve_resources_folder(
    *,
    root_folder_id: str,
    resources_folder_id: str = "",
    resources_folder_name: str = "Guías PDF y recursos",
    credentials_path: Path | str | None = None,
    create_if_missing: bool = True,
) -> tuple[str | None, str, bool]:
    """Resolve the dedicated PDF/resources Drive folder (explicit ID or subfolder inside root)."""
    clean_id = resources_folder_id.strip()
    clean_name = resources_folder_name.strip() or "Guías PDF y recursos"
    try:
        creds_path = _resolve_credentials_path(credentials_path)
        service = _get_drive_client(creds_path)

        if clean_id:
            try:
                meta = _execute_with_retry(
                    service.files().get(
                        fileId=clean_id,
                        fields="id, name, mimeType, trashed",
                        supportsAllDrives=True,
                    ),
                    f"get_resources_folder({clean_id})",
                )
                if meta.get("trashed"):
                    raise DriveServiceError(
                        f"La carpeta DRIVE_RESOURCES_FOLDER_ID={clean_id} está en la papelera de Google Drive."
                    )
                return str(meta["id"]), str(meta.get("name", clean_name)), False
            except HttpError as exc:
                if exc.resp.status in {403, 404}:
                    sa_email = _get_service_account_email(creds_path)
                    email_hint = f" con '{sa_email}'" if sa_email else ""
                    raise DriveServiceError(
                        f"No se puede acceder a DRIVE_RESOURCES_FOLDER_ID={clean_id} "
                        f"(HTTP {exc.resp.status}). Verifica el ID y que esté compartida{email_hint}."
                    ) from exc
                raise

        norm_target = _normalize_match_text(clean_name)
        q = (
            f"'{root_folder_id}' in parents "
            f"and mimeType = '{GOOGLE_FOLDER_MIME_TYPE}' "
            "and trashed = false"
        )
        resp = _execute_with_retry(
            service.files().list(
                q=q,
                spaces="drive",
                corpora="allDrives",
                fields="files(id, name)",
                pageSize=100,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ),
            f"find_resources_folder({root_folder_id})",
        )
        for item in resp.get("files", []):
            fname = str(item.get("name", "")).strip()
            if _normalize_match_text(fname) == norm_target:
                return str(item["id"]), fname, False

        if not create_if_missing:
            return None, clean_name, False

        created_id = _create_subfolder(service, root_folder_id, clean_name)
        logger.info("Carpeta de recursos '%s' creada en Drive (%s).", clean_name, created_id)
        return created_id, clean_name, True
    except HttpError as exc:
        raise DriveServiceError(
            f"Error resolviendo carpeta de recursos '{clean_name}': {exc}"
        ) from exc


def ensure_file_public_read_link(
    file_id: str,
    credentials_path: Path | str | None = None,
) -> str:
    """Ensure anyone-with-link reader access on a resource file and return its `webViewLink`."""
    service = _get_drive_client(credentials_path)
    try:
        perms_resp = _execute_with_retry(
            service.permissions().list(
                fileId=file_id,
                fields="permissions(id, type, role)",
                supportsAllDrives=True,
            ),
            f"list_resource_permissions({file_id})",
        )
        has_anyone_reader = any(
            str(p.get("type", "")).lower() == "anyone"
            and str(p.get("role", "")).lower() in {"reader", "commenter", "writer"}
            for p in perms_resp.get("permissions", [])
        )
    except HttpError:
        has_anyone_reader = False

    if not has_anyone_reader:
        try:
            _execute_with_retry(
                service.permissions().create(
                    fileId=file_id,
                    body={"role": "reader", "type": "anyone"},
                    fields="id",
                    supportsAllDrives=True,
                ),
                f"create_resource_public_read({file_id})",
            )
        except HttpError as perm_exc:
            logger.warning(
                "No se pudo asignar permiso público de lectura al recurso %s: %s",
                file_id,
                perm_exc,
            )

    meta = _execute_with_retry(
        service.files().get(
            fileId=file_id,
            fields="id, webViewLink",
            supportsAllDrives=True,
        ),
        f"get_resource_link({file_id})",
    )
    view_link = str(meta.get("webViewLink", "")).strip()
    return view_link or f"https://drive.google.com/file/d/{file_id}/view"


def _extract_resource_preview_text(
    service: Resource,
    file_meta: dict[str, Any],
    credentials_path: Path | str | None = None,
    max_chars: int = 2500,
) -> str:
    """Best-effort extract readable excerpt from PDF, DOCX, Google Doc, or text resource."""
    file_id = str(file_meta.get("id", ""))
    mime_type = str(file_meta.get("mimeType", "")).lower()
    lower_name = str(file_meta.get("name", "")).lower()

    is_doc = mime_type == GOOGLE_DOC_MIME_TYPE
    is_text = mime_type.startswith("text/") or lower_name.endswith((".txt", ".md"))
    is_docx = mime_type == DOCX_MIME_TYPE or lower_name.endswith(".docx")
    is_pdf = mime_type == PDF_MIME_TYPE or lower_name.endswith(".pdf")
    if not (is_doc or is_text or is_docx or is_pdf):
        return ""

    try:
        if is_doc or is_text:
            text = get_guidelines_text(file_id, credentials_path=credentials_path)
        else:
            raw_bytes: bytes = _execute_with_retry(
                service.files().get_media(fileId=file_id, supportsAllDrives=True),
                f"download_resource_preview({file_id})",
            )
            text = _extract_docx_text(raw_bytes) if is_docx else _extract_pdf_text(raw_bytes)
        clean = re.sub(r"\s+", " ", text).strip()
        return clean[:max_chars]
    except Exception as exc:
        logger.debug("No se pudo extraer texto previo del recurso %s: %s", file_id, exc)
        return ""


def sync_resources_folder(
    *,
    root_folder_id: str,
    resources_folder_id: str = "",
    resources_folder_name: str = "Guías PDF y recursos",
    state_path: Path | str | None = None,
    credentials_path: Path | str | None = None,
    create_if_missing: bool = True,
) -> ResourceSyncResult:
    """Scan `Guías PDF y recursos`, detect newly uploaded files, and update `state.json`."""
    resolved_id, resolved_name, created = resolve_resources_folder(
        root_folder_id=root_folder_id,
        resources_folder_id=resources_folder_id,
        resources_folder_name=resources_folder_name,
        credentials_path=credentials_path,
        create_if_missing=create_if_missing,
    )
    if not resolved_id:
        return ResourceSyncResult(
            folder_id="",
            folder_name=resolved_name,
            folder_created=False,
            newly_added=[],
            total_resources=0,
        )

    service = _get_drive_client(credentials_path)
    query = (
        f"'{resolved_id}' in parents "
        f"and mimeType != '{GOOGLE_FOLDER_MIME_TYPE}' "
        "and trashed = false"
    )
    resp = _execute_with_retry(
        service.files().list(
            q=query,
            spaces="drive",
            corpora="allDrives",
            fields="files(id, name, mimeType, size, modifiedTime, webViewLink)",
            orderBy="modifiedTime desc",
            pageSize=100,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ),
        f"list_resources_folder({resolved_id})",
    )
    drive_items = list(resp.get("files", []))
    drive_by_id = {str(item["id"]): item for item in drive_items if item.get("id")}

    path = _get_state_path(state_path)
    newly_added: list[dict[str, Any]] = []

    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()

        recorded = dict(state.get("resource_files") or {})
        # Remove deleted/trashed files from active catalog
        active_recorded: dict[str, Any] = {}
        for fid, rec in recorded.items():
            if fid in drive_by_id and isinstance(rec, dict):
                # Keep name/url synced if renamed
                updated_rec = dict(rec)
                updated_rec["name"] = str(drive_by_id[fid].get("name", rec.get("name", fid)))
                active_recorded[fid] = updated_rec

        for fid, item in drive_by_id.items():
            if fid in active_recorded:
                continue
            share_url = ensure_file_public_read_link(fid, credentials_path=credentials_path)
            preview_text = _extract_resource_preview_text(
                service,
                item,
                credentials_path=credentials_path,
            )
            entry = {
                "file_id": fid,
                "name": str(item.get("name", fid)),
                "mime_type": str(item.get("mimeType", "")),
                "size": int(item.get("size", 0) or 0),
                "url": share_url,
                "preview_text": preview_text[:1500],
                "summary": preview_text[:280] if preview_text else "",
                "suggested_use": "",
                "detected_at": datetime.now(timezone.utc).isoformat(),
            }
            active_recorded[fid] = entry
            newly_added.append(dict(entry))

        state["resource_files"] = active_recorded
        _save_state_unlocked(state, path)

    return ResourceSyncResult(
        folder_id=resolved_id,
        folder_name=resolved_name,
        folder_created=created,
        newly_added=newly_added,
        total_resources=len(active_recorded),
    )


def update_resource_summary(
    file_id: str,
    summary: str,
    suggested_use: str = "",
    state_path: Path | str | None = None,
) -> None:
    """Update the stored summary and suggested DM usage for a synced resource file."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()
        resources = dict(state.get("resource_files") or {})
        if file_id in resources and isinstance(resources[file_id], dict):
            resources[file_id]["summary"] = summary.strip()
            if suggested_use.strip():
                resources[file_id]["suggested_use"] = suggested_use.strip()
            state["resource_files"] = resources
            _save_state_unlocked(state, path)


def get_resources_catalog(state_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Return active PDF/guide resources tracked in `state.json`."""
    state = load_state(state_path)
    raw = state.get("resource_files") or {}
    return [dict(v) for v in raw.values() if isinstance(v, dict)]


def format_tiktok_week_key(reference_dt: datetime) -> str:
    """Return canonical week key `YYYY-MM-W<N>` for `reference_dt`."""
    week_num, _, _ = compute_month_week_info(reference_dt)
    return f"{reference_dt.strftime('%Y-%m')}-W{week_num}"


def parse_tiktok_week_key(
    week_key: str,
    tz: tzinfo | None = None,
) -> tuple[datetime, str]:
    """Parse `YYYY-MM-W<N>` into `(reference_dt, period_label)`."""
    match = re.fullmatch(r"(\d{4})-(\d{2})-W(\d{1,2})", week_key.strip())
    if not match:
        raise ValueError(f"Clave de semana inválida: {week_key}")
    year = int(match.group(1))
    month = int(match.group(2))
    week_idx = int(match.group(3))
    weeks = list_month_weeks(year, month)
    if not (1 <= week_idx <= len(weeks)):
        raise ValueError(f"Semana {week_idx} fuera de rango para {year}/{month:02d}.")
    s_day, e_day = weeks[week_idx - 1]
    target_dt = datetime(year, month, e_day, 20, 0, 0, tzinfo=tz)
    period_label = f"Semana {week_idx} ({s_day:02d}/{month:02d} al {e_day:02d}/{month:02d})"
    return target_dt, period_label


def get_tiktok_weekly_snapshots(
    week_key: str,
    state_path: Path | str | None = None,
) -> dict[str, Any]:
    """Return persisted TikTok screenshot analytics snapshot for `week_key`."""
    state = load_state(state_path)
    snapshots = state.get("tiktok_weekly_snapshots") or {}
    entry = snapshots.get(week_key)
    return dict(entry) if isinstance(entry, dict) else {}


def append_tiktok_weekly_captures_batch(
    week_key: str,
    *,
    week_num: int,
    year: int,
    month: int,
    period_label: str,
    captures_data: list[dict[str, Any]],
    state_path: Path | str | None = None,
) -> tuple[dict[str, Any], list[str], int]:
    """Append a batch of extracted TikTok captures to `week_key`, deduplicating by `image_sha256`.

    Returns `(updated_bucket, added_capture_ids, skipped_duplicates)`.
    """
    path = _get_state_path(state_path)
    now_iso = datetime.now(timezone.utc).isoformat()

    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            state = _empty_state()

        snapshots = dict(state.get("tiktok_weekly_snapshots") or {})
        existing = snapshots.get(week_key)
        bucket = dict(existing) if isinstance(existing, dict) else {}
        captures = list(bucket.get("captures") or []) if isinstance(bucket.get("captures"), list) else []

        seen_hashes = {
            str(item.get("image_sha256") or "").strip()
            for item in captures
            if isinstance(item, dict) and str(item.get("image_sha256") or "").strip()
        }
        added_ids: list[str] = []
        skipped_duplicates = 0

        for raw_item in captures_data:
            entry_data = dict(raw_item)
            img_hash = str(entry_data.get("image_sha256") or "").strip()
            if img_hash and img_hash in seen_hashes:
                skipped_duplicates += 1
                continue
            if img_hash:
                seen_hashes.add(img_hash)
            capture_id = str(entry_data.get("capture_id") or uuid.uuid4().hex[:8]).strip()
            entry_data["capture_id"] = capture_id
            entry_data.setdefault("captured_at", now_iso)
            captures.append(entry_data)
            added_ids.append(capture_id)

        bucket.update(
            {
                "week_key": week_key,
                "week_num": int(week_num),
                "year": int(year),
                "month": int(month),
                "period_label": period_label,
                "updated_at": now_iso,
                "captures": captures,
            }
        )
        snapshots[week_key] = bucket
        state["tiktok_weekly_snapshots"] = snapshots
        _save_state_unlocked(state, path)
        return dict(bucket), added_ids, skipped_duplicates


def append_tiktok_weekly_capture(
    week_key: str,
    *,
    week_num: int,
    year: int,
    month: int,
    period_label: str,
    capture_data: dict[str, Any],
    state_path: Path | str | None = None,
) -> dict[str, Any]:
    """Append an extracted TikTok screenshot capture to `week_key` in `state.json`."""
    bucket, _, _ = append_tiktok_weekly_captures_batch(
        week_key,
        week_num=week_num,
        year=year,
        month=month,
        period_label=period_label,
        captures_data=[capture_data],
        state_path=state_path,
    )
    return bucket


def move_tiktok_weekly_captures_batch(
    source_week_key: str,
    capture_ids: list[str],
    *,
    target_week_key: str,
    week_num: int,
    year: int,
    month: int,
    period_label: str,
    state_path: Path | str | None = None,
) -> int:
    """Move `capture_ids` from `source_week_key` to `target_week_key`; return count moved."""
    target_set = {str(cid).strip() for cid in capture_ids if str(cid).strip()}
    if not target_set:
        return 0
    if source_week_key == target_week_key:
        return len(target_set)
    path = _get_state_path(state_path)
    now_iso = datetime.now(timezone.utc).isoformat()

    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            return 0

        snapshots = dict(state.get("tiktok_weekly_snapshots") or {})
        src_bucket = snapshots.get(source_week_key)
        if not isinstance(src_bucket, dict):
            return 0
        src_captures = list(src_bucket.get("captures") or [])
        moved_items: list[dict[str, Any]] = []
        remaining: list[dict[str, Any]] = []
        for item in src_captures:
            if isinstance(item, dict) and str(item.get("capture_id", "")) in target_set:
                moved_items.append(dict(item))
            else:
                remaining.append(item)

        if not moved_items:
            return 0

        if remaining:
            src_updated = dict(src_bucket)
            src_updated["captures"] = remaining
            src_updated["updated_at"] = now_iso
            snapshots[source_week_key] = src_updated
        else:
            snapshots.pop(source_week_key, None)

        dst_existing = snapshots.get(target_week_key)
        dst_bucket = dict(dst_existing) if isinstance(dst_existing, dict) else {}
        dst_captures = list(dst_bucket.get("captures") or []) if isinstance(dst_bucket.get("captures"), list) else []
        dst_captures.extend(moved_items)
        dst_bucket.update(
            {
                "week_key": target_week_key,
                "week_num": int(week_num),
                "year": int(year),
                "month": int(month),
                "period_label": period_label,
                "updated_at": now_iso,
                "captures": dst_captures,
            }
        )
        snapshots[target_week_key] = dst_bucket
        state["tiktok_weekly_snapshots"] = snapshots
        _save_state_unlocked(state, path)
        return len(moved_items)


def move_tiktok_weekly_capture(
    source_week_key: str,
    capture_id: str,
    *,
    target_week_key: str,
    week_num: int,
    year: int,
    month: int,
    period_label: str,
    state_path: Path | str | None = None,
) -> bool:
    """Move a single TikTok capture from `source_week_key` to `target_week_key`."""
    return (
        move_tiktok_weekly_captures_batch(
            source_week_key,
            [capture_id],
            target_week_key=target_week_key,
            week_num=week_num,
            year=year,
            month=month,
            period_label=period_label,
            state_path=state_path,
        )
        > 0
    )


def remove_tiktok_weekly_captures_batch(
    week_key: str,
    capture_ids: list[str],
    state_path: Path | str | None = None,
) -> int:
    """Remove `capture_ids` from `week_key` and return how many were removed."""
    target_set = {str(cid).strip() for cid in capture_ids if str(cid).strip()}
    if not target_set:
        return 0
    path = _get_state_path(state_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            return 0

        snapshots = dict(state.get("tiktok_weekly_snapshots") or {})
        bucket = snapshots.get(week_key)
        if not isinstance(bucket, dict):
            return 0
        captures = list(bucket.get("captures") or [])
        remaining = [
            item for item in captures if not (isinstance(item, dict) and str(item.get("capture_id", "")) in target_set)
        ]
        removed_count = len(captures) - len(remaining)
        if removed_count <= 0:
            return 0

        if remaining:
            updated = dict(bucket)
            updated["captures"] = remaining
            updated["updated_at"] = now_iso
            snapshots[week_key] = updated
        else:
            snapshots.pop(week_key, None)
        state["tiktok_weekly_snapshots"] = snapshots
        _save_state_unlocked(state, path)
        return removed_count


def remove_tiktok_weekly_capture(
    week_key: str,
    capture_id: str,
    state_path: Path | str | None = None,
) -> bool:
    """Remove a single TikTok capture by `capture_id` from `week_key`."""
    return remove_tiktok_weekly_captures_batch(week_key, [capture_id], state_path=state_path) > 0


def clear_tiktok_weekly_captures(
    week_key: str,
    state_path: Path | str | None = None,
) -> int:
    """Delete all saved TikTok captures for `week_key` and return how many were removed."""
    path = _get_state_path(state_path)
    with _STATE_LOCK:
        try:
            state = _read_state_unlocked(path)
        except DriveServiceError:
            return 0
        snapshots = dict(state.get("tiktok_weekly_snapshots") or {})
        bucket = snapshots.pop(week_key, None)
        if not isinstance(bucket, dict):
            return 0
        removed_count = len(bucket.get("captures") or [])
        state["tiktok_weekly_snapshots"] = snapshots
        _save_state_unlocked(state, path)
        return removed_count


def format_resources_catalog_context(resources: list[dict[str, Any]], limit: int = 15) -> str:
    """Format the Drive resources catalog for Gemini prompts."""
    if not resources:
        return ""
    lines: list[str] = [
        "Archivos disponibles en la carpeta universal 'Guías PDF y recursos' de Google Drive "
        "(úsalos en `target_link` SOLO cuando el contenido de la pauta realmente amerite entregar ese recurso puntual):"
    ]
    for idx, item in enumerate(resources[:limit], start=1):
        name = str(item.get("name", "Recurso")).strip()
        url = str(item.get("url", "")).strip()
        summary = str(item.get("summary", "")).strip()
        suggested = str(item.get("suggested_use", "")).strip()
        line = f"{idx}. {name} -> {url}"
        if summary:
            line += f"\n   Contenido: {summary}"
        if suggested:
            line += f"\n   Uso sugerido: {suggested}"
        lines.append(line)
    return "\n".join(lines)
