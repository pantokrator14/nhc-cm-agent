"""Telegram Human-in-the-Loop approval bot, multimodal analysis, and publication orchestrator."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import Settings
from drive_service import (
    SPANISH_WEEKDAYS,
    DriveOAuthExpiredError,
    DriveServiceError,
    DriveStorageQuotaError,
    GoogleOAuthStatus,
    TempPublicLink,
    UnpublishedGuidelineItem,
    _entry_matches_ig_post,
    _match_entry_to_drive_file,
    _normalize_match_text,
    _strip_published_marker,
    append_entry_to_monthly_doc,
    append_or_create_scripts_doc,
    append_tiktok_weekly_capture,
    append_tiktok_weekly_captures_batch,
    check_google_oauth_token_health,
    clear_drive_file_published,
    clear_meta_auth_state,
    clear_tiktok_weekly_captures,
    collect_previous_weekly_reports,
    compute_month_week_info,
    compute_next_numbering_and_filename,
    create_or_update_google_doc,
    diff_guideline_snapshots,
    download_drive_file_to_temp,
    ensure_current_month_folder,
    ensure_statistics_week_folder,
    find_unpublished_guidelines,
    format_dm_learning_context,
    format_guideline_entry_lines,
    format_manual_guideline_changes_context,
    format_resources_catalog_context,
    format_tiktok_week_key,
    get_admin_profiles,
    get_dm_learning_memory,
    get_effective_meta_token,
    get_guideline_month_snapshot,
    get_guidelines_text,
    get_monthly_doc_metadata,
    get_monthly_guidelines,
    get_next_location_label,
    get_performance_memory,
    get_resources_catalog,
    get_scheduled_times_from_state,
    get_tiktok_weekly_snapshots,
    guideline_entry_snapshot,
    inspect_guidelines,
    is_comment_processed,
    is_last_weekly_report_of_month,
    list_month_media_files,
    load_scheduled_sessions,
    load_state,
    mark_comment_processed,
    mark_drive_file_published,
    mark_entry_published_in_monthly_doc,
    mark_file_state,
    mark_guideline_header_published,
    mark_guideline_snapshot_published,
    move_tiktok_weekly_capture,
    move_tiktok_weekly_captures_batch,
    parse_guidelines_entries,
    parse_tiktok_week_key,
    record_dm_learning_example,
    record_manual_guideline_change,
    remove_scheduled_session,
    remove_tiktok_weekly_capture,
    remove_tiktok_weekly_captures_batch,
    rename_drive_file,
    resequence_month_guidelines_and_drive,
    resolve_metrics_reference_dt,
    resolve_month_publications_folder_id,
    revoke_public_permission,
    save_admin_profile,
    save_guideline_month_snapshot,
    save_performance_memory,
    save_scheduled_session,
    set_temp_public_link,
    sync_resources_folder,
    unmark_entry_published_in_monthly_doc,
    unmark_guideline_header_published,
    unmark_guideline_snapshot_published,
    update_entry_in_monthly_doc,
    update_resource_summary,
    upload_file_to_drive,
    upsert_guideline_entry_snapshot,
)
from gemini_agent import (
    MAX_INSTAGRAM_HASHTAGS,
    IgReplySuggestions,
    PostProposal,
    RevisionResult,
    TrendPostIdea,
    TrendReport,
    VideoScriptResult,
    _default_dm_message,
    ensure_dm_website_cta,
    extract_tiktok_stats_from_image,
    fetch_social_trends_brief,
    generate_ig_reply_suggestions,
    generate_post_proposal,
    generate_trend_ideas,
    generate_video_script,
    generate_weekly_metrics_report,
    is_story_filename,
    normalize_hashtags,
    revise_post_proposal,
    summarize_uploaded_resource,
)
from instagram_webhook import _process_comment_event
from meta_ads_service import (
    MetaAdsError,
    fetch_meta_ads_weekly_insights,
    list_accessible_ad_accounts,
    promote_instagram_post,
)
from meta_publisher import (
    MetaTokenStatus,
    check_and_refresh_meta_token,
    check_instagram_media_exists,
    fetch_instagram_dm_messages_detailed,
    fetch_instagram_dm_messages_with_status,
    fetch_instagram_media_context,
    fetch_instagram_user_profile,
    fetch_instagram_weekly_metrics,
    fetch_media_comments_for_polling,
    fetch_recent_instagram_media,
    publish_carousel_to_instagram,
    publish_to_instagram,
    resolve_instagram_location_id,
    send_instagram_comment_reply,
    send_instagram_dm,
)
from tiktok_publisher import (
    TikTokPublisherError,
    fetch_tiktok_recent_videos,
    publish_video_to_tiktok,
)

logger = logging.getLogger(__name__)

TELEGRAM_MAX_MESSAGE_LENGTH = 4096
TELEGRAM_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB Telegram Bot API download cap
MAX_MULTIMODAL_DOWNLOAD_BYTES = 500 * 1024 * 1024  # 500 MB


def _drive_file_link_html(file_id: str, label: str) -> str:
    clean_id = (file_id or "").strip()
    clean_label = label or clean_id or "Archivo"
    if clean_id and not clean_id.startswith("tg_pending_"):
        return f'<a href="https://drive.google.com/file/d/{html.escape(clean_id)}/view">{html.escape(clean_label)}</a>'
    return f"<code>{html.escape(clean_label)}</code>"


@dataclass(slots=True)
class ProposalSession:
    """In-memory state for a post proposal awaiting human approval or scheduled execution."""

    proposal_id: str
    month_folder_id: str
    file_metadata: dict[str, Any]
    guidelines_text: str
    proposal: PostProposal
    status: str = "pending"  # pending | scheduled | publishing | published | discarded | failed
    message_id: int | None = None
    last_feedback: str = ""
    revision_history: list[str] = field(default_factory=list)
    initial_dm_message: str = ""
    dm_feedback_notes: list[str] = field(default_factory=list)
    is_existing_guideline: bool = False
    existing_doc_header: str = ""
    doc_header: str = ""
    technical_note: str = ""
    location_label: str = ""
    admin_messages: dict[int, int] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(slots=True)
class CaptureBatch:
    """In-memory debounce buffer grouping multiple TikTok screenshots sent together."""

    batch_id: str
    chat_id: int
    target_dt: datetime
    period_label: str
    is_current_week: bool
    has_explicit_week: bool
    items: list[tuple[str, str, str, str | None]] = field(default_factory=list)
    status_message: Any | None = None
    last_status_edit: float = 0.0
    flush_task: asyncio.Task[None] | None = None


@dataclass(slots=True)
class IgInteractionSession:
    """In-memory state for an incoming IG comment or DM awaiting admin approval."""

    interaction_id: str
    event_id: str
    interaction_type: str  # COMMENT | DM
    sender_id: str
    sender_label: str
    message_text: str
    media_id: str = ""
    post_context: str = ""
    suggested_replies: list[str] = field(default_factory=list)
    reasoning: str = ""
    urgency: str = "media"
    status: str = "pending"  # pending | replied | ignored
    admin_messages: dict[int, int] = field(default_factory=dict)
    handled_by: str = ""
    sent_reply_text: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(slots=True)
class CaptureBatch:
    """In-memory debounce buffer grouping multiple TikTok screenshots sent together."""

    batch_id: str
    chat_id: int
    target_dt: datetime
    period_label: str
    is_current_week: bool
    has_explicit_week: bool
    items: list[tuple[str, str, str, str | None]] = field(default_factory=list)
    status_message: Any | None = None
    last_status_edit: float = 0.0
    flush_task: asyncio.Task[None] | None = None


def _inspect_video_technical_specs(
    media_path: Path | None,
    file_metadata: dict[str, Any],
) -> str:
    """Check resolution, aspect ratio (9:16), duration, and file size via `ffprobe`."""
    if media_path is None or not media_path.is_file() or not _is_video_metadata(file_metadata):
        return ""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return ""

    try:
        proc = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-show_entries",
                "format=duration,size",
                "-of",
                "json",
                str(media_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return ""
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        fmt = data.get("format") or {}
        width = int(streams[0].get("width", 0)) if streams else 0
        height = int(streams[0].get("height", 0)) if streams else 0
        duration = float(fmt.get("duration") or 0.0)
        size_bytes = int(fmt.get("size") or media_path.stat().st_size)
        size_mb = size_bytes / (1024 * 1024)

        parts: list[str] = []
        warnings: list[str] = []
        if width and height:
            orientation = "vertical" if height >= width else "horizontal"
            parts.append(f"{width}×{height} ({orientation})")
            if width > height:
                warnings.append("conviene 9:16 vertical para Reels/TikTok")
        if duration > 0:
            parts.append(f"{duration:.0f}s")
            if duration > 90:
                warnings.append("supera 90s (límite recomendado Reels)")
            elif duration < 3:
                warnings.append("dura menos de 3s")
        parts.append(f"{size_mb:.1f} MB")
        if size_mb > 250:
            warnings.append("archivo muy pesado (>250 MB)")

        summary = " • ".join(parts)
        if warnings:
            return f"⚠️ {summary} ({'; '.join(warnings)})"
        return f"✅ {summary}"
    except Exception:
        return ""


def _is_carousel_metadata(file_metadata: dict[str, Any]) -> bool:
    return bool(file_metadata.get("is_carousel")) or bool(file_metadata.get("carousel_items"))


def _is_video_metadata(file_metadata: dict[str, Any]) -> bool:
    if _is_carousel_metadata(file_metadata):
        return False
    mime_type = str(file_metadata.get("mimeType", "")).lower()
    name = str(file_metadata.get("name", "")).lower()
    return mime_type.startswith("video/") or name.endswith(".mp4")


def _build_approval_keyboard(
    proposal_id: str,
    show_force_apply: bool = False,
    is_existing_guideline: bool = False,
    show_tiktok_toggle: bool = False,
    publish_to_tiktok: bool = True,
    show_dm_edit: bool = True,
) -> InlineKeyboardMarkup:
    approve_label = (
        "✅ Guardar en Pautas y Programar"
        if is_existing_guideline
        else "✅ Aprobar y Programar"
    )
    rows = [
        [
            InlineKeyboardButton(
                approve_label,
                callback_data=f"approve:{proposal_id}",
            )
        ]
    ]
    if is_existing_guideline:
        rows.append(
            [
                InlineKeyboardButton(
                    "💾 Solo actualizar Doc Pautas",
                    callback_data=f"save_doc_only:{proposal_id}",
                )
            ]
        )
    if show_tiktok_toggle:
        tt_label = (
            "🎵 TikTok (Orgánico): SÍ"
            if publish_to_tiktok
            else "🎵 TikTok (Orgánico): NO"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    tt_label,
                    callback_data=f"toggle_tiktok:{proposal_id}",
                )
            ]
        )
    if show_force_apply:
        rows.append(
            [
                InlineKeyboardButton(
                    "⚡ Aplicar exactamente mi cambio",
                    callback_data=f"force_edit:{proposal_id}",
                )
            ]
        )
    if show_dm_edit:
        rows.append(
            [
                InlineKeyboardButton(
                    "✉️ Editar mensaje DM",
                    callback_data=f"edit_dm:{proposal_id}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                "✏️ Pedir Cambio",
                callback_data=f"edit:{proposal_id}",
            ),
            InlineKeyboardButton(
                "❌ Cancelar" if is_existing_guideline else "❌ Descartar",
                callback_data=f"discard:{proposal_id}",
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _format_proposal_html(
    session: ProposalSession,
    header: str = "📸 Nueva propuesta de pauta (archivo nuevo)",
    ai_note: str = "",
    saved_audience_name: str = "mujeres",
    tiktok_configured: bool = False,
) -> str:
    p = session.proposal
    raw_fname = str(session.file_metadata.get("name", "Sin nombre"))
    filename = (
        f"{html.escape(raw_fname)} <i>(se subirá a Drive al aprobar)</i>"
        if session.file_metadata.get("pending_drive_upload")
        else _drive_file_link_html(str(session.file_metadata.get("id", "")), raw_fname)
    )
    is_carousel = _is_carousel_metadata(session.file_metadata)
    carousel_items = session.file_metadata.get("carousel_items") or []
    is_video = _is_video_metadata(session.file_metadata)
    media_type = html.escape(p.media_type)
    if p.media_type == "STORIES":
        category_label = "Historia IG (24h)"
    else:
        category_label = "Pro Tip (Mar/Jue/Sáb)" if p.post_category == "PRO_TIP" else "Principal (Lun/Mié/Vie)"
    short_title = html.escape(p.short_title) if p.short_title else "N/A"
    content_summary = html.escape(p.content_summary) if p.content_summary else "N/A"
    scheduled_time = html.escape(p.scheduled_time)
    schedule_reasoning = html.escape(p.schedule_reasoning) if p.schedule_reasoning else ""
    trend_alignment = html.escape(p.trend_alignment) if p.trend_alignment else ""

    if p.promote_in_ads:
        total_usd = round(p.ads_daily_budget_usd * p.ads_duration_days, 2)
        ads_badge = (
            f"✅ SÍ promocionar (${p.ads_daily_budget_usd:.2f}/día × "
            f"{p.ads_duration_days} días = ${total_usd:.2f} USD | "
            f"Público: '{saved_audience_name}' + tarjeta de la cuenta)"
        )
    else:
        ads_badge = "⚪ Orgánico (no promocionar)"
    ads_detail = html.escape(p.ads_recommendation) if p.ads_recommendation else ""

    if p.media_type == "STORIES":
        tiktok_badge = "⚪ No aplica (las Historias de Instagram no se publican en TikTok)"
    elif is_carousel:
        tiktok_badge = "⚪ No aplica (TikTok vía API solo admite videos MP4, no carruseles)"
    elif not is_video:
        tiktok_badge = "⚪ No aplica (TikTok vía API solo admite videos MP4)"
    elif not p.publish_to_tiktok:
        tiktok_badge = "⚪ Omitido (solo Instagram)"
    elif tiktok_configured:
        tiktok_badge = "✅ SÍ — Orgánico (sin pauta pagada)"
    else:
        tiktok_badge = "🟡 Listo en orgánico (falta configurar TIKTOK_* en .env)"

    hook_title = html.escape(p.hook_title) if p.hook_title else "N/A"
    keyword_display = html.escape(p.keyword) if p.has_keyword_cta and p.keyword else "Ninguna"
    link_display = html.escape(p.target_link) if p.has_keyword_cta and p.target_link else "N/A"
    reply_display = (
        html.escape(p.public_reply_text)
        if p.has_keyword_cta and p.public_reply_text
        else "N/A"
    )
    dm_message_display = (
        f"\n<i>{html.escape(p.dm_message)}</i>"
        if p.has_keyword_cta and p.dm_message
        else " N/A"
    )
    caption = html.escape(p.caption)
    hashtag_list = p.hashtags.split()
    hashtags = html.escape(p.hashtags)

    note_block = f"💡 <b>Razonamiento IA:</b>\n<i>{html.escape(ai_note)}</i>\n\n" if ai_note else ""
    doc_line = (
        f"📌 <b>Pauta en Doc:</b> <code>{html.escape(session.existing_doc_header)}</code>\n"
        if session.is_existing_guideline and session.existing_doc_header
        else ""
    )
    carousel_line = (
        f"🖼️ <b>Carrusel:</b> {len(carousel_items)} diapositivas detectadas en carpeta\n"
        if is_carousel and carousel_items
        else ""
    )
    tech_line = (
        f"🎞️ <b>Video:</b> {html.escape(session.technical_note)}\n"
        if session.technical_note
        else ""
    )

    location_line = (
        "📍 <b>Ubicación (IG):</b> California\n"
        if p.media_type != "STORIES"
        else ""
    )

    if p.media_type == "STORIES":
        meta_block = (
            f"<b>{html.escape(header)}</b>\n\n"
            + note_block
            + doc_line
            + f"📁 <b>Archivo:</b> {filename}\n"
            + tech_line
            + f"🎥 <b>Contenido analizado:</b> <i>{content_summary}</i>\n"
            f"🏷️ <b>Cadencia / Título:</b> {category_label} — {short_title}\n"
            f"🎬 <b>Formato:</b> {media_type}\n"
            f"🕒 <b>Fecha y hora sugerida:</b> <code>{scheduled_time}</code>\n"
            + (f"   <i>{schedule_reasoning}</i>\n" if schedule_reasoning else "")
            + (f"📈 <b>Tendencia aplicada:</b> <i>{trend_alignment}</i>\n" if trend_alignment else "")
            + f"🎯 <b>Gancho / Título:</b> {hook_title}\n"
            f"📣 <b>Meta Ads (IG):</b> {html.escape(ads_badge)}\n"
            + (f"   <i>{ads_detail}</i>\n" if ads_detail else "")
            + f"🎵 <b>TikTok (Orgánico):</b> {html.escape(tiktok_badge)}\n\n"
            + (
                "💬 <b>Nota / Comentario opcional (las Historias no llevan caption):</b>\n"
                if caption
                else "ℹ️ <i>Historia de 24h (sin caption ni hashtags).</i>"
            )
        )
        hashtags_block = ""
    else:
        meta_block = (
            f"<b>{html.escape(header)}</b>\n\n"
            + note_block
            + doc_line
            + f"📁 <b>Archivo:</b> {filename}\n"
            + carousel_line
            + tech_line
            + f"🎥 <b>Contenido analizado:</b> <i>{content_summary}</i>\n"
            f"🏷️ <b>Cadencia / Título:</b> {category_label} — {short_title}\n"
            f"🎬 <b>Formato:</b> {media_type}\n"
            + location_line
            + f"🕒 <b>Fecha y hora sugerida:</b> <code>{scheduled_time}</code>\n"
            + (f"   <i>{schedule_reasoning}</i>\n" if schedule_reasoning else "")
            + (f"📈 <b>Tendencia aplicada:</b> <i>{trend_alignment}</i>\n" if trend_alignment else "")
            + f"🎯 <b>Gancho / Título:</b> {hook_title}\n"
            f"📣 <b>Meta Ads (IG):</b> {html.escape(ads_badge)}\n"
            + (f"   <i>{ads_detail}</i>\n" if ads_detail else "")
            + f"🎵 <b>TikTok (Orgánico):</b> {html.escape(tiktok_badge)}\n"
            f"🔑 <b>Palabra clave (IG):</b> <code>{keyword_display}</code>\n"
            f"🔗 <b>Enlace DM:</b> {link_display}\n"
            f"💬 <b>Respuesta pública:</b> {reply_display}\n"
            f"✉️ <b>Mensaje DM automático:</b>{dm_message_display}\n\n"
            f"📝 <b>Caption sugerido:</b>\n"
        )
        hashtags_block = (
            f"\n\n🏷️ <b>Hashtags ({len(hashtag_list)}/{MAX_INSTAGRAM_HASHTAGS}):</b>\n{hashtags}"
            if hashtags
            else ""
        )
    text = meta_block + caption + hashtags_block

    if len(text) > TELEGRAM_MAX_MESSAGE_LENGTH:
        max_caption_len = max(
            0,
            TELEGRAM_MAX_MESSAGE_LENGTH - len(meta_block) - len(hashtags_block) - 10,
        )
        text = meta_block + caption[:max_caption_len] + "..." + hashtags_block
    return text


class NelHealthCoachBot:
    """Coordinates multimodal Gemini drafting, Telegram approval, and publication."""

    def __init__(
        self,
        settings: Settings,
        scheduler: AsyncIOScheduler,
        poll_interval_minutes: int = 5,
        scan_callback: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings
        self.scheduler = scheduler
        self.poll_interval_minutes = poll_interval_minutes
        self.scan_callback = scan_callback
        self.application: Application | None = None
        self.pending_proposals: dict[str, ProposalSession] = {}
        self.awaiting_feedback_proposal_id: str | None = None
        self.awaiting_feedback_by_chat: dict[int, str] = {}
        self.awaiting_dm_edit_by_chat: dict[int, str] = {}
        self.cached_unpublished_pautas: dict[str, UnpublishedGuidelineItem] = {}
        self.cached_pautas_month_folder_id: str = ""
        self.cached_pautas_guidelines_text: str = ""
        self.cached_pautas_show_all: bool = False
        self.cached_reopen_candidates: dict[str, dict[str, Any]] = {}
        self.notified_overdue_by_day: dict[str, set[str]] = {}
        self.cached_trend_ideas: list[TrendPostIdea] = []
        self.pending_ig_interactions: dict[str, IgInteractionSession] = {}
        self.awaiting_ig_reply_id: str | None = None
        self.awaiting_ig_reply_by_chat: dict[int, str] = {}
        self.awaiting_ig_refine_by_chat: dict[int, str] = {}
        self.notified_meta_token_day: str = ""
        self.last_meta_token_status: MetaTokenStatus | None = None
        self.notified_google_oauth_day: str = ""
        self.last_google_oauth_status: GoogleOAuthStatus | None = None
        self._media_group_week_cache: dict[str, tuple[datetime, str, float]] = {}
        self._capture_batches: dict[int, CaptureBatch] = {}
        self._capture_batch_ids: dict[str, list[str]] = {}
        self.capture_batch_delay_seconds: float = 2.5
        self._known_admin_profiles: dict[int, dict[str, str]] = {}

    def _serialize_session(self, session: ProposalSession) -> dict[str, Any]:
        return {
            "proposal_id": session.proposal_id,
            "month_folder_id": session.month_folder_id,
            "file_metadata": session.file_metadata,
            "guidelines_text": session.guidelines_text,
            "proposal": session.proposal.model_dump(),
            "status": session.status,
            "is_existing_guideline": session.is_existing_guideline,
            "existing_doc_header": session.existing_doc_header,
            "doc_header": session.doc_header,
            "technical_note": session.technical_note,
            "location_label": session.location_label,
            "initial_dm_message": session.initial_dm_message,
            "dm_feedback_notes": list(session.dm_feedback_notes),
        }

    async def _persist_scheduled_session(self, session: ProposalSession) -> None:
        await asyncio.to_thread(
            save_scheduled_session,
            session.proposal_id,
            self._serialize_session(session),
            self.settings.state_file_path,
        )

    async def rehydrate_scheduled_jobs(self) -> None:
        """Restore persisted `APPROVED` jobs from `state.json` after a restart."""
        saved = await asyncio.to_thread(load_scheduled_sessions, self.settings.state_file_path)
        if not saved:
            return

        now_utc = datetime.now(timezone.utc)
        restored_count = 0
        missed_sessions: list[ProposalSession] = []

        for proposal_id, payload in saved.items():
            try:
                proposal = PostProposal.model_validate(payload["proposal"])
                scheduled_dt = datetime.fromisoformat(proposal.scheduled_time)
                if scheduled_dt.tzinfo is None:
                    scheduled_dt = scheduled_dt.replace(tzinfo=self._get_reference_now().tzinfo)

                session = ProposalSession(
                    proposal_id=proposal_id,
                    month_folder_id=str(payload.get("month_folder_id", "")),
                    file_metadata=dict(payload.get("file_metadata", {})),
                    guidelines_text=str(payload.get("guidelines_text", "")),
                    proposal=proposal,
                    status="scheduled",
                    is_existing_guideline=bool(payload.get("is_existing_guideline", False)),
                    existing_doc_header=str(payload.get("existing_doc_header", "")),
                    doc_header=str(payload.get("doc_header", "")),
                    technical_note=str(payload.get("technical_note", "")),
                    location_label="" if proposal.media_type == "STORIES" else "California",
                    initial_dm_message=str(payload.get("initial_dm_message", proposal.dm_message)),
                    dm_feedback_notes=[str(n) for n in (payload.get("dm_feedback_notes") or [])],
                )
            except Exception as exc:
                logger.warning("No se pudo restaurar sesión programada %s: %s", proposal_id, exc)
                continue

            if scheduled_dt.astimezone(timezone.utc) > now_utc:
                self.pending_proposals[proposal_id] = session
                self.scheduler.add_job(
                    self.execute_publication,
                    trigger=DateTrigger(run_date=scheduled_dt),
                    args=[proposal_id],
                    id=f"publish_{proposal_id}",
                    replace_existing=True,
                    misfire_grace_time=3600,
                )
                restored_count += 1
            else:
                session.status = "pending"
                self.pending_proposals[proposal_id] = session
                missed_sessions.append(session)

        if restored_count:
            logger.info("Se rehidrataron %d publicaciones programadas desde state.json.", restored_count)

        for missed in missed_sessions:
            file_name = str(missed.file_metadata.get("name", missed.proposal.short_title))
            await self._send_admin_message(
                text=self._format_session_html(
                    missed,
                    header=f"⏰ Publicación pendiente tras reinicio ({file_name})",
                    ai_note=(
                        "Su horario programado pasó mientras el agente estaba apagado. "
                        "Elige si deseas publicarla ahora, reprogramar su fecha/hora o cancelarla."
                    ),
                ),
                reply_markup=self._build_session_keyboard(missed),
            )

    def _format_session_html(
        self,
        session: ProposalSession,
        header: str = "📸 Nueva propuesta de pauta (archivo nuevo)",
        ai_note: str = "",
    ) -> str:
        return _format_proposal_html(
            session,
            header=header,
            ai_note=ai_note,
            saved_audience_name=self.settings.meta_saved_audience_name,
            tiktok_configured=self.settings.tiktok_enabled,
        )

    def _build_session_keyboard(
        self,
        session: ProposalSession,
        show_force_apply: bool = False,
    ) -> InlineKeyboardMarkup:
        return _build_approval_keyboard(
            session.proposal_id,
            show_force_apply=show_force_apply,
            is_existing_guideline=session.is_existing_guideline,
            show_tiktok_toggle=(
                _is_video_metadata(session.file_metadata)
                and not _is_carousel_metadata(session.file_metadata)
                and session.proposal.media_type != "STORIES"
            ),
            publish_to_tiktok=session.proposal.publish_to_tiktok,
            show_dm_edit=(session.proposal.media_type != "STORIES"),
        )

    def _build_scheduled_keyboard(self, proposal_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✏️ Editar pauta programada",
                        callback_data=f"edit_scheduled:{proposal_id}",
                    ),
                    InlineKeyboardButton(
                        "🛑 Cancelar programación",
                        callback_data=f"unschedule:{proposal_id}",
                    ),
                ]
            ]
        )

    def _load_dm_learning_context_sync(self) -> str:
        try:
            mem = get_dm_learning_memory(self.settings.state_file_path)
            return format_dm_learning_context(mem)
        except Exception:
            return ""

    def _load_resources_context_sync(self) -> str:
        try:
            catalog = get_resources_catalog(self.settings.state_file_path)
            return format_resources_catalog_context(catalog)
        except Exception:
            return ""

    async def sync_and_notify_resources(self) -> Any:
        """Scan `Guías PDF y recursos`, register new files, and notify admins via Telegram."""
        result = await asyncio.to_thread(
            sync_resources_folder,
            root_folder_id=self.settings.drive_root_folder_id,
            resources_folder_id=self.settings.drive_resources_folder_id,
            resources_folder_name=self.settings.drive_resources_folder_name,
            state_path=self.settings.state_file_path,
            credentials_path=self.settings.google_application_credentials,
            create_if_missing=True,
        )
        if result.folder_created and result.folder_id:
            folder_url = f"https://drive.google.com/drive/folders/{result.folder_id}"
            await self.notify_info(
                f"📁 <b>Carpeta universal conectada:</b> <code>{html.escape(result.folder_name)}</code>\n"
                "Ya puedes subir ahí tus guías en PDF o documentos de apoyo. Cuando subas un archivo nuevo te avisaré por aquí.\n\n"
                f"🔗 <a href=\"{folder_url}\">Abrir {html.escape(result.folder_name)} en Google Drive</a>"
            )

        for item in result.newly_added:
            fname = str(item.get("name", "Archivo"))
            fid = str(item.get("file_id", ""))
            url = str(item.get("url", ""))
            preview = str(item.get("preview_text", ""))
            summary, suggested = await asyncio.to_thread(
                summarize_uploaded_resource,
                fname,
                preview,
                self.settings.gemini_api_key,
                self.settings.gemini_model,
            )
            if fid:
                await asyncio.to_thread(
                    update_resource_summary,
                    fid,
                    summary,
                    suggested,
                    self.settings.state_file_path,
                )
            folder_url = (
                f"https://drive.google.com/drive/folders/{result.folder_id}"
                if result.folder_id
                else ""
            )
            msg_lines = [
                f"📚 <b>Nuevo archivo subido a <code>{html.escape(result.folder_name)}</code></b>\n",
                f"📄 <b>Archivo:</b> <code>{html.escape(fname)}</code>",
            ]
            if url:
                msg_lines.append(f"🔗 <b>Enlace para DMs (lectura/descarga):</b> {html.escape(url)}")
            if summary:
                msg_lines.append(f"📝 <b>Resumen:</b> {html.escape(summary)}")
            if suggested:
                msg_lines.append(f"💡 <b>Uso sugerido en DMs:</b> {html.escape(suggested)}")
            if folder_url:
                msg_lines.append(f"\n📂 <a href=\"{folder_url}\">Abrir carpeta {html.escape(result.folder_name)}</a>")
            await self.notify_info("\n".join(msg_lines))

        return result

    async def _record_dm_learning_if_changed(
        self,
        session: ProposalSession,
        previous_dm: str = "",
        feedback: str = "",
    ) -> bool:
        p = session.proposal
        current_dm = p.dm_message.strip()
        if not p.has_keyword_cta or not current_dm:
            return False
        if (
            current_dm == previous_dm.strip()
            and current_dm == session.initial_dm_message.strip()
            and not feedback.strip()
        ):
            return False

        clean_feedback = feedback.strip()
        if clean_feedback and clean_feedback not in session.dm_feedback_notes:
            session.dm_feedback_notes.append(clean_feedback)
        try:
            return await asyncio.to_thread(
                record_dm_learning_example,
                proposal_id=session.proposal_id,
                updated_dm=current_dm,
                previous_dm=session.initial_dm_message or previous_dm,
                feedback=clean_feedback,
                keyword=p.keyword,
                post_title=p.short_title or session.existing_doc_header,
                target_link=p.target_link,
                public_reply_text=p.public_reply_text,
                state_path=self.settings.state_file_path,
            )
        except Exception as exc:
            logger.warning("No se pudo guardar aprendizaje de DM: %s", exc)
            return False

    def _get_reference_now(self) -> datetime:
        return datetime.now(self.settings.tzinfo)

    def _get_effective_meta_token(self) -> str:
        return get_effective_meta_token(
            self.settings.meta_access_token,
            state_path=self.settings.state_file_path,
        )

    @staticmethod
    def _clean_str_attr(obj: Any, attr: str) -> str:
        val = getattr(obj, attr, None)
        return val.strip() if isinstance(val, str) else ""

    @classmethod
    def _extract_profile_from_obj(cls, obj: Any) -> dict[str, str]:
        if obj is None:
            return {}
        username = cls._clean_str_attr(obj, "username").lstrip("@")
        full_name = cls._clean_str_attr(obj, "full_name")
        first_name = cls._clean_str_attr(obj, "first_name")
        last_name = cls._clean_str_attr(obj, "last_name")
        if not full_name and (first_name or last_name):
            full_name = " ".join(p for p in (first_name, last_name) if p).strip()
        profile: dict[str, str] = {}
        if username:
            profile["username"] = username
        if full_name:
            profile["full_name"] = full_name
        if first_name:
            profile["first_name"] = first_name
        if last_name:
            profile["last_name"] = last_name
        return profile

    def _profile_matches_tech_admin(self, profile: dict[str, str]) -> bool:
        if not profile:
            return False
        username = str(profile.get("username", "") or "").lstrip("@").strip().lower()
        target_usernames = {
            u.lstrip("@").strip().lower()
            for u in self.settings.telegram_tech_admin_usernames
            if u.lstrip("@").strip()
        }
        if username and username in target_usernames:
            return True

        target_names = {
            _normalize_match_text(name)
            for name in self.settings.telegram_tech_admin_names
            if name.strip()
        }
        if not target_names:
            return False
        combined_name = " ".join(
            p for p in (profile.get("first_name", ""), profile.get("last_name", "")) if p
        ).strip()
        for candidate in (profile.get("full_name", ""), combined_name):
            if candidate and _normalize_match_text(candidate) in target_names:
                return True
        return False

    def _store_admin_profile(self, chat_id: int, profile: dict[str, str]) -> None:
        if not profile:
            return
        existing = self._known_admin_profiles.get(chat_id)
        if existing == profile:
            return
        self._known_admin_profiles[chat_id] = dict(profile)
        try:
            save_admin_profile(chat_id, profile, self.settings.state_file_path)
        except Exception as exc:
            logger.debug("No se pudo guardar perfil de admin %s en state.json: %s", chat_id, exc)

    def _record_admin_profile_from_update(self, update: Update) -> None:
        chat = getattr(update, "effective_chat", None)
        if chat is None or not isinstance(getattr(chat, "id", None), int):
            return
        profile = self._extract_profile_from_obj(getattr(update, "effective_user", None))
        if not profile:
            profile = self._extract_profile_from_obj(chat)
        if profile:
            self._store_admin_profile(chat.id, profile)

    def _get_cached_tech_admin_chat_ids(self) -> list[int]:
        if self.settings.telegram_tech_admin_chat_ids:
            return list(dict.fromkeys(self.settings.telegram_tech_admin_chat_ids))
        persisted: dict[str, dict[str, str]] = {}
        try:
            persisted = get_admin_profiles(self.settings.state_file_path)
        except Exception:
            persisted = {}
        matched: list[int] = []
        for cid in self.settings.telegram_admin_chat_ids:
            profile = self._known_admin_profiles.get(cid) or persisted.get(str(cid), {})
            if profile and cid not in self._known_admin_profiles:
                self._known_admin_profiles[cid] = dict(profile)
            if self._profile_matches_tech_admin(profile):
                matched.append(cid)
        return matched

    async def _resolve_tech_admin_chat_ids(self) -> list[int]:
        """Return chat IDs authorized to receive technical OAuth/key renewal alerts."""
        cached = self._get_cached_tech_admin_chat_ids()
        if cached:
            return cached

        if self.application is not None and hasattr(self.application.bot, "get_chat"):
            for cid in self.settings.telegram_admin_chat_ids:
                try:
                    chat_obj = await self.application.bot.get_chat(cid)
                except Exception as exc:
                    logger.debug("No se pudo consultar get_chat(%s) para identificar admin técnico: %s", cid, exc)
                    continue
                profile = self._extract_profile_from_obj(chat_obj)
                if profile:
                    self._store_admin_profile(cid, profile)
                    if self._profile_matches_tech_admin(profile) and cid not in cached:
                        cached.append(cid)
        return cached

    @staticmethod
    def _is_credential_or_oauth_alert(message: str) -> bool:
        norm = _normalize_match_text(message)
        keywords = (
            "oauth",
            "invalid_grant",
            "meta_access_token",
            "error validating access token",
            "tiktok_refresh_token",
            "tiktok_client_",
            "renovando token",
            "renovar token",
            "token expiro",
            "token expirado",
            "token vencido",
            "token invalido",
            "google_oauth_setup",
            "estado de credenciales",
        )
        return any(kw in norm for kw in keywords)

    def _is_authorized_admin(self, update: Update) -> bool:
        chat = update.effective_chat
        allowed_ids = set(self.settings.telegram_admin_chat_ids) | set(
            self.settings.telegram_tech_admin_chat_ids
        )
        if chat is None or chat.id not in allowed_ids:
            logger.warning(
                "Acceso ignorado de chat_id no autorizado: %s",
                chat.id if chat else "None",
            )
            return False
        self._record_admin_profile_from_update(update)
        return True

    def _resolve_admin_actor_name(self, update: Update) -> str:
        user = update.effective_user
        if user is None:
            return "Admin"
        full_name = str(getattr(user, "full_name", "") or "").strip()
        if full_name:
            return full_name
        first_name = str(getattr(user, "first_name", "") or "").strip()
        last_name = str(getattr(user, "last_name", "") or "").strip()
        combined = " ".join(part for part in (first_name, last_name) if part).strip()
        if combined:
            return combined
        username = str(getattr(user, "username", "") or "").strip()
        if username:
            return f"@{username}"
        return str(getattr(user, "id", "") or "Admin")

    async def _broadcast_admin_message(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        parse_mode: str | None = ParseMode.HTML,
    ) -> dict[int, int]:
        if self.application is None:
            raise RuntimeError("Telegram Application no inicializada.")
        sent: dict[int, int] = {}
        last_exc: Exception | None = None
        for chat_id in self.settings.telegram_admin_chat_ids:
            try:
                msg = await self.application.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                    disable_web_page_preview=True,
                )
                sent[chat_id] = msg.message_id
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "No se pudo enviar mensaje a chat_id=%s: %s",
                    chat_id,
                    exc,
                )
        if not sent and last_exc is not None:
            raise last_exc
        return sent

    async def _broadcast_admin_document(
        self,
        document_bytes: bytes,
        filename: str,
        caption: str = "",
    ) -> bool:
        if self.application is None or not hasattr(self.application.bot, "send_document"):
            return False
        sent_any = False
        for chat_id in self.settings.telegram_admin_chat_ids:
            try:
                bio = BytesIO(document_bytes)
                bio.name = filename
                await self.application.bot.send_document(
                    chat_id=chat_id,
                    document=bio,
                    filename=filename,
                    caption=caption[:1024] if caption else None,
                    parse_mode=ParseMode.HTML if caption else None,
                )
                sent_any = True
            except Exception as exc:
                logger.warning(
                    "No se pudo enviar documento '%s' a chat_id=%s: %s",
                    filename,
                    chat_id,
                    exc,
                )
        return sent_any

    async def _send_admin_message(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        parse_mode: str | None = ParseMode.HTML,
    ) -> int:
        sent = await self._broadcast_admin_message(
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
        primary_id = self.settings.telegram_admin_chat_id
        return sent.get(primary_id) or next(iter(sent.values()))

    async def _send_tech_admin_message(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
        parse_mode: str | None = ParseMode.HTML,
        target_chat_id: int | None = None,
    ) -> int | None:
        """Send technical OAuth/key reminders strictly to the designated tech admin(s) only."""
        if self.application is None:
            raise RuntimeError("Telegram Application no inicializada.")

        tech_ids = await self._resolve_tech_admin_chat_ids()
        if target_chat_id is not None:
            recipients = [target_chat_id] if (not tech_ids or target_chat_id in tech_ids) else tech_ids
        else:
            recipients = tech_ids

        if not recipients:
            logger.warning(
                "Omitiendo envío de alerta OAuth/claves: no se identificó al administrador técnico "
                "(@j_adamm28 / Julio José Adam Martínez). Configura TELEGRAM_TECH_ADMIN_CHAT_IDS en .env."
            )
            return None

        sent: dict[int, int] = {}
        last_exc: Exception | None = None
        for chat_id in recipients:
            try:
                msg = await self.application.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                    disable_web_page_preview=True,
                )
                sent[chat_id] = msg.message_id
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "No se pudo enviar alerta técnica a chat_id=%s: %s",
                    chat_id,
                    exc,
                )
        if not sent and last_exc is not None:
            raise last_exc
        return next(iter(sent.values())) if sent else None

    async def _send_session_card(
        self,
        session: ProposalSession,
        *,
        header: str = "📸 Nueva propuesta de pauta (archivo nuevo)",
        ai_note: str = "",
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> int:
        sent_map = await self._broadcast_admin_message(
            text=self._format_session_html(session, header=header, ai_note=ai_note),
            reply_markup=reply_markup,
        )
        session.admin_messages = sent_map
        primary_id = self.settings.telegram_admin_chat_id
        msg_id = sent_map.get(primary_id) or next(iter(sent_map.values()))
        session.message_id = msg_id
        return msg_id

    async def _sync_proposal_cards(
        self,
        session: ProposalSession,
        *,
        header: str,
        ai_note: str = "",
        reply_markup: InlineKeyboardMarkup | None = None,
        fallback_query: Any | None = None,
    ) -> None:
        text = self._format_session_html(session, header=header, ai_note=ai_note)
        edited_any = False
        if self.application is not None and session.admin_messages:
            for chat_id, msg_id in session.admin_messages.items():
                try:
                    await self.application.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=msg_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=reply_markup,
                        disable_web_page_preview=True,
                    )
                    edited_any = True
                except Exception as exc:
                    logger.debug(
                        "No se pudo sincronizar propuesta %s en chat_id=%s: %s",
                        session.proposal_id,
                        chat_id,
                        exc,
                    )
        if not edited_any and fallback_query is not None:
            await fallback_query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )

    async def notify_error(self, message: str) -> None:
        """Send an error alert to Telegram (routing OAuth/key alerts strictly to tech admin)."""
        try:
            text = f"⚠️ <b>Alerta del Agente</b>\n\n<pre>{html.escape(message)}</pre>"
            if self._is_credential_or_oauth_alert(message):
                await self._send_tech_admin_message(text=text)
            else:
                await self._send_admin_message(text=text)
        except Exception as notify_exc:
            logger.error("No se pudo enviar alerta de error por Telegram: %s", notify_exc)

    async def notify_info(self, html_message: str) -> None:
        """Send an informational notification to the Telegram admin chat."""
        try:
            await self._send_admin_message(text=html_message)
        except Exception as notify_exc:
            logger.error("No se pudo enviar notificación por Telegram: %s", notify_exc)

    def has_active_session_for_file(self, file_id: str) -> bool:
        """Return True if a file already has an active in-flight proposal session."""
        return any(
            s.file_metadata.get("id") == file_id
            and s.status in {"pending", "scheduled", "publishing"}
            for s in self.pending_proposals.values()
        )

    async def _send_long_html_message(
        self,
        html_text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> int:
        """Send HTML text safely splitting across paragraphs if longer than Telegram's 4096-char limit."""
        if len(html_text) <= TELEGRAM_MAX_MESSAGE_LENGTH:
            return await self._send_admin_message(text=html_text, reply_markup=reply_markup)

        chunks: list[str] = []
        current = ""
        for paragraph in html_text.split("\n\n"):
            candidate = f"{current}\n\n{paragraph}" if current else paragraph
            if len(candidate) <= TELEGRAM_MAX_MESSAGE_LENGTH - 20:
                current = candidate
            else:
                if current:
                    chunks.append(current)
                    current = paragraph
                else:
                    # Single paragraph > limit: hard split safely
                    for i in range(0, len(paragraph), TELEGRAM_MAX_MESSAGE_LENGTH - 50):
                        chunks.append(paragraph[i : i + TELEGRAM_MAX_MESSAGE_LENGTH - 50])
                    current = ""
        if current:
            chunks.append(current)

        last_msg_id = 0
        for idx, chunk in enumerate(chunks):
            markup = reply_markup if idx == len(chunks) - 1 else None
            last_msg_id = await self._send_admin_message(text=chunk, reply_markup=markup)
        return last_msg_id

    def _active_scheduler_file_ids(self) -> set[str]:
        active_job_ids = {job.id for job in self.scheduler.get_jobs() if job.id.startswith("publish_")}
        file_ids: set[str] = set()
        for pid, sess in self.pending_proposals.items():
            if f"publish_{pid}" in active_job_ids or sess.status in {"scheduled", "publishing"}:
                fid = str(sess.file_metadata.get("id", ""))
                if fid:
                    file_ids.add(fid)
        return file_ids

    async def _clear_session_reply_markups(self, session: ProposalSession) -> None:
        if self.application is None or not session.admin_messages:
            return
        for cid, mid in session.admin_messages.items():
            try:
                await self.application.bot.edit_message_reply_markup(
                    chat_id=cid,
                    message_id=mid,
                    reply_markup=None,
                )
            except Exception:
                pass

    def _remove_scheduler_job(self, job_id: str) -> bool:
        """Remove all scheduler jobs matching `job_id` (handles unstarted APScheduler pending lists)."""
        removed = False
        try:
            while self.scheduler.get_job(job_id) is not None:
                self.scheduler.remove_job(job_id)
                removed = True
        except Exception as exc:
            logger.debug("No se pudo remover job %s del scheduler: %s", job_id, exc)
        return removed

    async def _cancel_scheduled_jobs_for_file(
        self,
        file_id: str,
        *,
        exclude_proposal_id: str = "",
        reason_header: str = "",
    ) -> int:
        """Cancel APScheduler jobs and remove `scheduled_sessions` for `file_id` (prevents duplicates)."""
        target_fid = str(file_id or "").strip()
        if not target_fid:
            return 0

        candidate_pids: list[str] = []
        seen_pids: set[str] = set()

        for pid, sess in list(self.pending_proposals.items()):
            if pid == exclude_proposal_id:
                continue
            if str(sess.file_metadata.get("id", "")).strip() == target_fid and sess.status == "scheduled":
                seen_pids.add(pid)
                candidate_pids.append(pid)

        saved_sessions = await asyncio.to_thread(
            load_scheduled_sessions,
            self.settings.state_file_path,
        )
        for pid, payload in saved_sessions.items():
            if pid == exclude_proposal_id or pid in seen_pids:
                continue
            saved_fid = str((payload.get("file_metadata") or {}).get("id", "")).strip()
            if saved_fid == target_fid:
                seen_pids.add(pid)
                candidate_pids.append(pid)

        for job in list(self.scheduler.get_jobs()):
            if not job.id.startswith("publish_"):
                continue
            pid = job.id[len("publish_"):]
            if pid == exclude_proposal_id or pid in seen_pids:
                continue
            sess = self.pending_proposals.get(pid)
            if sess is not None and str(sess.file_metadata.get("id", "")).strip() == target_fid:
                seen_pids.add(pid)
                candidate_pids.append(pid)

        cancelled_count = 0
        for pid in candidate_pids:
            self._remove_scheduler_job(f"publish_{pid}")

            await asyncio.to_thread(
                remove_scheduled_session,
                pid,
                self.settings.state_file_path,
            )

            old_sess = self.pending_proposals.get(pid)
            if old_sess is not None:
                old_sess.status = "cancelled"
                if reason_header and old_sess.admin_messages:
                    try:
                        await self._sync_proposal_cards(
                            old_sess,
                            header=reason_header,
                            reply_markup=None,
                        )
                    except Exception:
                        await self._clear_session_reply_markups(old_sess)
                elif old_sess.admin_messages:
                    await self._clear_session_reply_markups(old_sess)
            cancelled_count += 1

        if cancelled_count:
            logger.info(
                "Se cancelaron %d programación(es) previa(s) para file_id=%s.",
                cancelled_count,
                target_fid,
            )
        return cancelled_count

    def _build_session_from_guideline(
        self,
        item: UnpublishedGuidelineItem,
        month_folder_id: str,
        guidelines_text: str,
    ) -> ProposalSession:
        entry = item.entry
        drive_file = item.drive_file or {}
        now = self._get_reference_now()
        scheduled_dt = entry.scheduled_dt or (now + timedelta(hours=2))
        if scheduled_dt.tzinfo is None:
            scheduled_dt = scheduled_dt.replace(tzinfo=now.tzinfo)

        file_name = str(drive_file.get("name", entry.header))
        mime_type = str(drive_file.get("mimeType", "")).lower()
        is_video = mime_type.startswith("video/") or file_name.lower().endswith(".mp4")
        is_story = (
            is_story_filename(file_name)
            or bool(re.match(r"^historia\b", entry.header.strip(), re.IGNORECASE))
            or "historia de 24h" in entry.ads_raw.lower()
        )
        media_type = "STORIES" if is_story else ("REELS" if is_video else "IMAGE")
        clean_hashtags = (
            ""
            if is_story
            else normalize_hashtags(entry.hashtags, max_count=MAX_INSTAGRAM_HASHTAGS)
        )

        resolved_dm = entry.dm_message.strip()
        resolved_link = entry.target_link.strip()
        if entry.has_keyword_cta and entry.keyword:
            if not resolved_link:
                resolved_link = self.settings.website_url
            if not resolved_dm:
                resolved_dm = _default_dm_message(
                    entry.keyword,
                    resolved_link,
                    website_url=self.settings.website_url,
                )
            else:
                resolved_dm = ensure_dm_website_cta(resolved_dm, self.settings.website_url)

        proposal = PostProposal(
            content_summary=f"Pauta existente del documento: {entry.header}",
            has_presenter_on_camera=(entry.post_category == "MAIN" and is_video),
            post_category=entry.post_category,
            short_title=entry.short_title or entry.header,
            hook_title=entry.hook_title or entry.short_title,
            caption=entry.caption if is_story else (entry.caption or entry.hook_title or entry.short_title),
            hashtags=clean_hashtags,
            trend_alignment="",
            media_type=media_type,
            scheduled_time=scheduled_dt.isoformat(),
            schedule_reasoning="Fecha/hora tomada del documento de Pautas.",
            promote_in_ads=entry.promote_in_ads,
            ads_daily_budget_usd=entry.ads_daily_budget_usd if entry.promote_in_ads else 0.0,
            ads_duration_days=entry.ads_duration_days if entry.promote_in_ads else 0,
            ads_recommendation=entry.ads_raw or ("Orgánico." if not entry.promote_in_ads else "Meta Ads."),
            has_keyword_cta=entry.has_keyword_cta,
            keyword=entry.keyword,
            target_link=resolved_link,
            dm_message=resolved_dm,
            public_reply_text=entry.public_reply_text,
            publish_to_tiktok=is_video and not is_story,
            tiktok_caption="" if is_story else (entry.caption or entry.hook_title or entry.short_title),
        )
        proposal_id = uuid.uuid4().hex[:10]
        return ProposalSession(
            proposal_id=proposal_id,
            month_folder_id=month_folder_id,
            file_metadata=dict(drive_file),
            guidelines_text=guidelines_text,
            proposal=proposal,
            initial_dm_message=resolved_dm,
            is_existing_guideline=True,
            existing_doc_header=entry.header,
        )

    async def propose_pending_files(
        self,
        month_folder_id: str,
        pending_files: list[dict[str, Any]],
        guidelines_text: str,
    ) -> None:
        """Download each unlisted file, analyze it multimodally with Gemini, and send to Telegram."""
        occupied_slots = await asyncio.to_thread(
            get_scheduled_times_from_state,
            self.settings.state_file_path,
        )
        for existing in self.pending_proposals.values():
            if existing.status in {"pending", "scheduled", "publishing"}:
                occupied_slots.append(existing.proposal.scheduled_time)

        trends_brief = ""
        try:
            trends_brief = await asyncio.to_thread(
                fetch_social_trends_brief,
                self._get_reference_now(),
                self.settings.gemini_api_key,
                self.settings.gemini_model,
                False,
            )
        except Exception as trend_exc:
            logger.warning("No se pudo obtener resumen de tendencias para el lote: %s", trend_exc)

        perf_memory = ""
        try:
            mem_data = await asyncio.to_thread(get_performance_memory, self.settings.state_file_path)
            perf_memory = str(mem_data.get("winning_insights", "")).strip()
        except Exception:
            perf_memory = ""
        dm_learning_ctx = await asyncio.to_thread(self._load_dm_learning_context_sync)
        resources_ctx = await asyncio.to_thread(self._load_resources_context_sync)
        manual_changes_ctx = await asyncio.to_thread(
            format_manual_guideline_changes_context,
            month_folder_id,
            6,
            self.settings.state_file_path,
        )
        guidelines_for_ai = (
            f"{guidelines_text.rstrip()}\n\n{manual_changes_ctx}"
            if manual_changes_ctx
            else guidelines_text
        )
        manual_ai_note = (
            "📝 Nota: Se detectaron cambios manuales recientes en el Doc Pautas; "
            "esta propuesta ya los toma en cuenta en los registros."
            if manual_changes_ctx
            else ""
        )

        for file_meta in pending_files:
            file_id = file_meta["id"]
            file_name = str(file_meta.get("name", file_id))

            if self.has_active_session_for_file(file_id):
                logger.debug(
                    "Archivo '%s' (%s) ya tiene una propuesta activa; se omite.",
                    file_name,
                    file_id,
                )
                continue

            temp_media_paths: list[Path] = []
            try:
                is_carousel = _is_carousel_metadata(file_meta)
                if is_carousel:
                    carousel_items = list(file_meta.get("carousel_items") or [])[:5]
                    for item in carousel_items:
                        item_id = str(item.get("id", ""))
                        item_name = str(item.get("name", item_id))
                        item_size = int(item.get("size", 0) or 0)
                        if not item_id or item_size > MAX_MULTIMODAL_DOWNLOAD_BYTES:
                            continue
                        try:
                            slide_path = await asyncio.to_thread(
                                download_drive_file_to_temp,
                                item_id,
                                item_name,
                                self.settings.google_application_credentials,
                            )
                            temp_media_paths.append(slide_path)
                        except Exception as dl_exc:
                            logger.warning(
                                "No se pudo descargar slide '%s' del carrusel '%s' (%s).",
                                item_name,
                                file_name,
                                dl_exc,
                            )
                    technical_note = (
                        f"Carrusel de {len(file_meta.get('carousel_items') or [])} diapositivas"
                    )
                else:
                    file_size = int(file_meta.get("size", 0) or 0)
                    if file_size <= MAX_MULTIMODAL_DOWNLOAD_BYTES:
                        try:
                            temp_path = await asyncio.to_thread(
                                download_drive_file_to_temp,
                                file_id,
                                file_name,
                                self.settings.google_application_credentials,
                            )
                            temp_media_paths.append(temp_path)
                        except Exception as dl_exc:
                            logger.warning(
                                "No se pudo descargar '%s' para análisis multimodal (%s); usando metadatos.",
                                file_name,
                                dl_exc,
                            )
                    else:
                        logger.warning(
                            "Archivo '%s' supera 500 MB (%d bytes); se analizará por metadatos.",
                            file_name,
                            file_size,
                        )

                    technical_note = await asyncio.to_thread(
                        _inspect_video_technical_specs,
                        temp_media_paths[0] if temp_media_paths else None,
                        file_meta,
                    )

                proposal = await asyncio.to_thread(
                    generate_post_proposal,
                    guidelines_for_ai,
                    file_meta,
                    self._get_reference_now(),
                    self.settings.gemini_api_key,
                    self.settings.gemini_model,
                    occupied_slots,
                    temp_media_paths[0] if temp_media_paths else None,
                    trends_brief,
                    perf_memory,
                    temp_media_paths if is_carousel else None,
                    dm_learning_ctx,
                    self.settings.website_url,
                    resources_ctx,
                )
                occupied_slots.append(proposal.scheduled_time)

                proposal_id = uuid.uuid4().hex[:10]
                next_loc_label = (
                    ""
                    if proposal.media_type == "STORIES"
                    else await asyncio.to_thread(
                        get_next_location_label,
                        advance=False,
                        state_path=self.settings.state_file_path,
                    )
                )
                session = ProposalSession(
                    proposal_id=proposal_id,
                    month_folder_id=month_folder_id,
                    file_metadata=file_meta,
                    guidelines_text=guidelines_text,
                    proposal=proposal,
                    initial_dm_message=proposal.dm_message,
                    technical_note=technical_note,
                    location_label=next_loc_label,
                )

                await self._send_session_card(
                    session,
                    ai_note=manual_ai_note,
                    reply_markup=self._build_session_keyboard(session),
                )
                self.pending_proposals[proposal_id] = session

                await asyncio.to_thread(
                    mark_file_state,
                    file_id,
                    "PENDING_APPROVAL",
                    {
                        "name": file_name,
                        "month_folder_id": month_folder_id,
                        "proposal_id": proposal_id,
                    },
                    self.settings.state_file_path,
                )
                logger.info(
                    "Propuesta multimodal enviada a Telegram para '%s' (proposal_id=%s).",
                    file_name,
                    proposal_id,
                )
            except Exception as exc:
                logger.exception(
                    "Error generando/enviando propuesta para '%s': %s",
                    file_name,
                    exc,
                )
                await self.notify_error(
                    f"Error procesando el archivo '{file_name}': {exc}"
                )
            finally:
                for p_tmp in temp_media_paths:
                    p_tmp.unlink(missing_ok=True)

    async def handle_callback(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Handle inline buttons for proposals, unpublished guidelines, and trend reports."""
        if not self._is_authorized_admin(update):
            return

        query = update.callback_query
        if query is None or not query.data:
            return
        try:
            await query.answer()
        except TelegramError as exc:
            logger.debug("No se pudo responder callback_query (posiblemente expiró): %s", exc)

        if ":" not in query.data:
            return
        action, target_id = query.data.split(":", 1)

        if action == "trends" and target_id == "refresh":
            await self._run_trends_analysis(reply_target=query.message, force_refresh=True)
            return

        if action == "script_idea":
            await self._handle_script_from_idea(query.message, target_id)
            return

        if action in {
            "ig_reply_send",
            "ig_reply_refine",
            "ig_reply_regen",
            "ig_reply_custom",
            "ig_reply_ignore",
        }:
            await self._handle_ig_reply_callback(update, query, action, target_id)
            return

        if action in {
            "pauta_open",
            "pauta_edit",
            "pauta_schedule",
            "pauta_unschedule",
            "pauta_mark_pub",
            "pauta_reopen",
            "pauta_show_all",
            "pauta_list",
            "pauta_refresh",
        }:
            await self._handle_pauta_callback(update, query, action, target_id)
            return

        if action == "edit_scheduled":
            await self._handle_edit_scheduled_callback(update, query, target_id)
            return

        if action == "unschedule":
            await self._handle_unschedule_callback(update, query, target_id)
            return

        if action == "cancel_all":
            await self._handle_cancel_all_callback(update, query, target_id)
            return

        if action == "reopen_pub":
            await self._handle_republish_callback(update, query, target_id)
            return

        if action == "reopen_show_all":
            await self._render_republicar_list(query.message, show_all_published=True)
            return

        if action == "summary_open":
            await self._handle_summary_callback(update, query, target_id)
            return

        if action in {
            "tt_report",
            "tt_mv_prev",
            "tt_mv_curr",
            "tt_mvb_prev",
            "tt_mvb_curr",
            "tt_del",
            "tt_delb",
            "tt_clear",
            "tt_list",
        }:
            await self._handle_tiktok_capture_callback(update, query, action, target_id)
            return

        proposal_id = target_id
        session = self.pending_proposals.get(proposal_id)
        if session is None:
            await query.edit_message_reply_markup(reply_markup=None)
            await self._send_admin_message(
                "⚠️ Esta propuesta ya expiró o fue procesada anteriormente."
            )
            return

        if session.status != "pending":
            await query.edit_message_reply_markup(reply_markup=None)
            await self._send_admin_message(
                f"ℹ️ Esta propuesta ya se encuentra en estado: <code>{html.escape(session.status)}</code>."
            )
            return

        file_name = str(session.file_metadata.get("name", session.file_metadata.get("id")))
        chat_id = update.effective_chat.id if update.effective_chat else self.settings.telegram_admin_chat_id
        actor = self._resolve_admin_actor_name(update)
        actor = self._resolve_admin_actor_name(update)

        if action == "toggle_tiktok":
            if _is_video_metadata(session.file_metadata):
                session.proposal.publish_to_tiktok = not session.proposal.publish_to_tiktok
            else:
                session.proposal.publish_to_tiktok = False
            await self._sync_proposal_cards(
                session,
                header="📸 Nueva propuesta de pauta (archivo nuevo)",
                reply_markup=self._build_session_keyboard(session),
                fallback_query=query,
            )
            return

        if action == "discard":
            await self._discard_pending_session(
                session,
                actor=actor,
                fallback_query=query,
            )
            return

        if action == "edit":
            self.awaiting_dm_edit_by_chat.pop(chat_id, None)
            self.awaiting_feedback_proposal_id = proposal_id
            self.awaiting_feedback_by_chat[chat_id] = proposal_id
            await query.message.reply_text(
                f"✏️ Escribe los cambios que deseas para <b>{html.escape(file_name)}</b> "
                "(caption, horario, Meta Ads, palabra clave, mensaje DM, etc.).\n"
                "Analizaré tu solicitud con criterio estratégico (y si insistes, aplicaré exactamente lo que indiques).",
                parse_mode=ParseMode.HTML,
            )
            return

        if action == "edit_dm":
            self.awaiting_feedback_by_chat.pop(chat_id, None)
            if self.awaiting_feedback_proposal_id == proposal_id:
                self.awaiting_feedback_proposal_id = None
            self.awaiting_dm_edit_by_chat[chat_id] = proposal_id
            kw_now = session.proposal.keyword or "INFO"
            dm_now = session.proposal.dm_message or "(aún vacío)"
            link_now = session.proposal.target_link or "Ninguno"
            await query.message.reply_text(
                f"✉️ <b>Editar mensaje DM automático</b> para <b>{html.escape(file_name)}</b>\n\n"
                f"🔑 <b>Palabra clave actual:</b> <code>{html.escape(kw_now)}</code>\n"
                f"🔗 <b>Enlace actual:</b> {html.escape(link_now)}\n"
                f"📝 <b>Mensaje DM actual:</b>\n<code>{html.escape(dm_now)}</code>\n\n"
                "Envía el <b>texto exacto</b> que quieres que el bot responda por DM privado a quien comente la palabra clave "
                "(o escribe <code>cancelar</code> para salir).\n"
                "<i>💡 Tip: Puedes usar <code>{username}</code> si quieres mencionar el @usuario. El agente aprenderá de tu edición para futuras pautas.</i>",
                parse_mode=ParseMode.HTML,
            )
            return

        if action == "force_edit":
            if not session.last_feedback:
                await query.message.reply_text(
                    "ℹ️ No hay un cambio previo pendiente para forzar. Pulsa ✏️ Pedir Cambio."
                )
                return

            await self._sync_proposal_cards(
                session,
                header=f"⏳ {actor} solicitó aplicar exactamente su instrucción...",
                reply_markup=None,
                fallback_query=query,
            )
            try:
                prev_dm = session.proposal.dm_message
                dm_learning_ctx = await asyncio.to_thread(self._load_dm_learning_context_sync)
                resources_ctx = await asyncio.to_thread(self._load_resources_context_sync)
                revision: RevisionResult = await asyncio.to_thread(
                    revise_post_proposal,
                    session.guidelines_text,
                    session.file_metadata,
                    session.proposal,
                    session.last_feedback,
                    self._get_reference_now(),
                    self.settings.gemini_api_key,
                    self.settings.gemini_model,
                    True,
                    session.revision_history,
                    None,
                    dm_learning_ctx,
                    self.settings.website_url,
                    resources_ctx,
                    requester_name=actor,
                )
                session.proposal = revision.proposal
                learned = await self._record_dm_learning_if_changed(
                    session,
                    previous_dm=prev_dm,
                    feedback=session.last_feedback,
                )
                note = revision.reasoning_message
                if learned:
                    note = f"{note}\n🧠 Aprendí de tu edición en el DM para futuras propuestas.".strip()
                await self._send_session_card(
                    session,
                    header=f"✅ Cambio aplicado exactamente según indicación de {actor}",
                    ai_note=note,
                    reply_markup=self._build_session_keyboard(session, show_force_apply=False),
                )
            except Exception as exc:
                logger.exception("Error forzando cambio en %s: %s", proposal_id, exc)
                await self.notify_error(f"Error aplicando tu cambio en '{file_name}': {exc}")
            return

        if action == "save_doc_only":
            if self.awaiting_feedback_proposal_id == proposal_id:
                self.awaiting_feedback_proposal_id = None
            for k_cid in [k for k, v in self.awaiting_dm_edit_by_chat.items() if v == proposal_id]:
                self.awaiting_dm_edit_by_chat.pop(k_cid, None)
            try:
                scheduled_dt = datetime.fromisoformat(session.proposal.scheduled_time)
            except ValueError as exc:
                await self.notify_error(f"Fecha inválida en pauta {proposal_id}: {exc}")
                return
            if scheduled_dt.tzinfo is None:
                scheduled_dt = scheduled_dt.replace(tzinfo=self._get_reference_now().tzinfo)

            session.status = "saved"
            try:
                doc_header, final_name = await asyncio.to_thread(
                    self._record_approval_in_drive_sync,
                    session,
                    scheduled_dt,
                )
                session.file_metadata["name"] = final_name
                if doc_header:
                    session.doc_header = doc_header
                await self._record_dm_learning_if_changed(
                    session,
                    previous_dm=session.initial_dm_message,
                )
                await query.edit_message_text(
                    text=self._format_session_html(
                        session,
                        header=f"💾 Documento Pautas actualizado por {actor} ({doc_header or final_name}) — Sin programar envío aún",
                    ),
                    parse_mode=ParseMode.HTML,
                    reply_markup=None,
                )
            except Exception as exc:
                logger.exception("Error actualizando solo Doc Pautas para %s: %s", proposal_id, exc)
                await self.notify_error(f"No se pudo actualizar el documento Pautas: {exc}")
            return

        if action == "approve":
            if self.awaiting_feedback_proposal_id == proposal_id:
                self.awaiting_feedback_proposal_id = None
            for k_cid in [k for k, v in self.awaiting_dm_edit_by_chat.items() if v == proposal_id]:
                self.awaiting_dm_edit_by_chat.pop(k_cid, None)

            try:
                scheduled_dt = datetime.fromisoformat(session.proposal.scheduled_time)
            except ValueError as exc:
                await self.notify_error(
                    f"Fecha programada inválida en propuesta {proposal_id}: {exc}"
                )
                return

            if scheduled_dt.tzinfo is None:
                scheduled_dt = scheduled_dt.replace(tzinfo=self._get_reference_now().tzinfo)

            session.status = "scheduled"
            await query.edit_message_text(
                text=self._format_session_html(
                    session,
                    header="⏳ Aprobando: actualizando Pautas y preparando publicación...",
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )

            file_id = session.file_metadata["id"]
            original_name = file_name
            doc_header = ""
            final_name = original_name
            drive_sync_warnings: list[str] = []

            try:
                doc_header, final_name = await asyncio.to_thread(
                    self._record_approval_in_drive_sync,
                    session,
                    scheduled_dt,
                )
                file_id = str(session.file_metadata.get("id", file_id))
                session.file_metadata["name"] = final_name
                if doc_header:
                    session.doc_header = doc_header
            except Exception as sync_exc:
                logger.exception(
                    "Error al actualizar Pautas / Drive para '%s': %s",
                    original_name,
                    sync_exc,
                )
                drive_sync_warnings.append(str(sync_exc))
                if str(session.file_metadata.get("id", "")).startswith("tg_pending_"):
                    session.status = "pending"
                    await self.notify_error(
                        f"No se pudo subir '{original_name}' a Google Drive, por lo que no se programó:\n{sync_exc}"
                    )
                    return

            now = datetime.now(timezone.utc)
            run_immediately = scheduled_dt.astimezone(timezone.utc) <= now
            run_date = now + timedelta(seconds=1) if run_immediately else scheduled_dt

            await asyncio.to_thread(
                mark_file_state,
                file_id,
                "APPROVED",
                {
                    "name": final_name,
                    "original_name": original_name,
                    "doc_header": doc_header,
                    "scheduled_time": scheduled_dt.isoformat(),
                },
                self.settings.state_file_path,
            )

            await self._persist_scheduled_session(session)
            await self._record_dm_learning_if_changed(
                session,
                previous_dm=session.initial_dm_message,
            )

            await self._cancel_scheduled_jobs_for_file(
                file_id,
                exclude_proposal_id=proposal_id,
                reason_header=f"🔄 Programación anterior reemplazada por edición de {actor}",
            )

            self.scheduler.add_job(
                self.execute_publication,
                trigger=DateTrigger(run_date=run_date),
                args=[proposal_id],
                id=f"publish_{proposal_id}",
                replace_existing=True,
                misfire_grace_time=3600,
            )

            status_header = (
                f"🚀 Aprobado por {actor} ({doc_header or final_name}) — Publicando inmediatamente"
                if run_immediately
                else f"✅ Aprobado por {actor} ({doc_header or final_name}) — Programado para {scheduled_dt.isoformat()}"
            )
            await self._sync_proposal_cards(
                session,
                header=status_header,
                reply_markup=None if run_immediately else self._build_scheduled_keyboard(proposal_id),
                fallback_query=query,
            )
            if drive_sync_warnings:
                await self.notify_error(
                    f"La publicación de '{original_name}' fue aprobada y programada, "
                    "pero hubo un problema actualizando Drive/Pautas:\n"
                    + "\n".join(drive_sync_warnings)
                )
        logger.info(
            "Propuesta %s (%s -> %s) aprobada. Ejecución programada para %s (inmediata=%s).",
            proposal_id,
            original_name,
            final_name,
            run_date.isoformat(),
            run_immediately,
        )

    async def _handle_edit_scheduled_callback(
        self,
        update: Update,
        query: Any,
        proposal_id: str,
    ) -> None:
        session = self.pending_proposals.get(proposal_id)
        if session is None or session.status != "scheduled":
            await query.edit_message_reply_markup(reply_markup=None)
            state_txt = html.escape(session.status) if session is not None else "expirada"
            await self._send_admin_message(
                f"ℹ️ Esta pauta ya no está en cola programada (estado: <code>{state_txt}</code>). Usa /pautas para revisar pendientes."
            )
            return

        chat_id = update.effective_chat.id if update.effective_chat else self.settings.telegram_admin_chat_id
        actor = self._resolve_admin_actor_name(update)
        file_name = str(session.file_metadata.get("name", session.file_metadata.get("id", "")))
        header_label = session.doc_header or session.existing_doc_header
        edit_session = ProposalSession(
            proposal_id=uuid.uuid4().hex[:10],
            month_folder_id=session.month_folder_id,
            file_metadata=dict(session.file_metadata),
            guidelines_text=session.guidelines_text,
            proposal=session.proposal.model_copy(deep=True),
            status="pending",
            is_existing_guideline=bool(header_label),
            existing_doc_header=header_label,
            doc_header=session.doc_header,
            technical_note=session.technical_note,
            location_label=session.location_label,
            initial_dm_message=session.initial_dm_message,
            dm_feedback_notes=list(session.dm_feedback_notes),
        )
        self.pending_proposals[edit_session.proposal_id] = edit_session
        self.awaiting_dm_edit_by_chat.pop(chat_id, None)
        self.awaiting_feedback_proposal_id = edit_session.proposal_id
        self.awaiting_feedback_by_chat[chat_id] = edit_session.proposal_id

        await self._send_session_card(
            edit_session,
            header=f"✏️ Editando pauta programada ({header_label or file_name})",
            ai_note=(
                "La programación actual sigue activa hasta que apruebes esta edición; "
                "al aprobarla se reemplazará automáticamente sin duplicados."
            ),
            reply_markup=self._build_session_keyboard(edit_session),
        )
        await query.message.reply_text(
            f"✏️ Escribe qué deseas cambiar de <b>{html.escape(header_label or file_name)}</b> "
            "(por ejemplo: fecha/hora, orden, activar o quitar Meta Ads, presupuesto/días, caption, hashtags, palabra clave, mensaje DM, TikTok, etc.).\n"
            "También puedes usar los botones de la tarjeta de arriba.",
            parse_mode=ParseMode.HTML,
        )

    async def _discard_pending_session(
        self,
        session: ProposalSession,
        *,
        actor: str,
        fallback_query: Any | None = None,
    ) -> None:
        """Discard a pending proposal session, clear awaiting prompts, and update cards."""
        proposal_id = session.proposal_id
        file_name = str(session.file_metadata.get("name", session.file_metadata.get("id", proposal_id)))
        session.status = "discarded"
        if self.awaiting_feedback_proposal_id == proposal_id:
            self.awaiting_feedback_proposal_id = None
        for k_cid in [k for k, v in self.awaiting_feedback_by_chat.items() if v == proposal_id]:
            self.awaiting_feedback_by_chat.pop(k_cid, None)
        for k_cid in [k for k, v in self.awaiting_dm_edit_by_chat.items() if v == proposal_id]:
            self.awaiting_dm_edit_by_chat.pop(k_cid, None)

        if session.file_metadata.get("pending_drive_upload"):
            local_media_raw = str(session.file_metadata.get("local_media_path", "")).strip()
            if local_media_raw:
                try:
                    Path(local_media_raw).unlink(missing_ok=True)
                except OSError:
                    pass
        elif not session.is_existing_guideline and session.file_metadata.get("id"):
            await asyncio.to_thread(
                mark_file_state,
                session.file_metadata["id"],
                "DISCARDED",
                {"name": file_name},
                self.settings.state_file_path,
            )
        await asyncio.to_thread(
            remove_scheduled_session,
            proposal_id,
            self.settings.state_file_path,
        )
        cancel_header = (
            f"❌ Edición cancelada por {actor} ({session.existing_doc_header})"
            if session.is_existing_guideline
            else f"❌ Propuesta descartada por {actor}"
        )
        if session.admin_messages or fallback_query is not None:
            await self._sync_proposal_cards(
                session,
                header=cancel_header,
                reply_markup=None,
                fallback_query=fallback_query,
            )
        logger.info("Propuesta %s (%s) descartada/cancelada por %s.", proposal_id, file_name, actor)

    async def _unschedule_session(
        self,
        proposal_id: str,
        *,
        actor: str,
        fallback_query: Any | None = None,
        payload: dict[str, Any] | None = None,
    ) -> bool:
        """Cancel a single scheduled publication job/session and revert its Drive file state."""
        session = self.pending_proposals.get(proposal_id)
        data = payload or {}
        file_meta = session.file_metadata if session is not None else (data.get("file_metadata") or {})
        file_id = str(file_meta.get("id", "")).strip()
        file_name = str(file_meta.get("name", file_id or proposal_id))
        doc_label = (
            (session.doc_header or session.existing_doc_header)
            if session is not None
            else str(data.get("doc_header") or data.get("existing_doc_header") or "")
        )
        is_existing = (
            session.is_existing_guideline
            if session is not None
            else bool(data.get("is_existing_guideline", False))
        )
        month_folder_id = (
            session.month_folder_id
            if session is not None
            else str(data.get("month_folder_id", ""))
        )

        removed_any = self._remove_scheduler_job(f"publish_{proposal_id}")

        if file_id:
            cancelled_for_file = await self._cancel_scheduled_jobs_for_file(
                file_id,
                exclude_proposal_id=proposal_id,
            )
            if cancelled_for_file:
                removed_any = True

        await asyncio.to_thread(
            remove_scheduled_session,
            proposal_id,
            self.settings.state_file_path,
        )
        if session is not None and session.status == "scheduled":
            removed_any = True
        if session is not None:
            session.status = "cancelled"
        if data:
            removed_any = True

        if file_id:
            if doc_label or is_existing:
                await asyncio.to_thread(
                    mark_file_state,
                    file_id,
                    "ALREADY_IN_GUIDELINES",
                    {"name": file_name, "matched_entry": doc_label or file_name},
                    self.settings.state_file_path,
                )
            else:
                await asyncio.to_thread(
                    mark_file_state,
                    file_id,
                    "PENDING_APPROVAL",
                    {"name": file_name, "month_folder_id": month_folder_id},
                    self.settings.state_file_path,
                )

        if session is not None and (session.admin_messages or fallback_query is not None):
            await self._sync_proposal_cards(
                session,
                header=f"🛑 Programación cancelada por {actor} ({doc_label or file_name}) — Ya no se publicará",
                reply_markup=None,
                fallback_query=fallback_query,
            )
        logger.info(
            "Programación %s (%s) cancelada manualmente por %s.",
            proposal_id,
            file_name,
            actor,
        )
        return removed_any

    async def _collect_scheduled_entries(self) -> list[dict[str, Any]]:
        """Collect all active scheduled publications across scheduler, memory, and `state.json`."""
        saved_sessions = await asyncio.to_thread(
            load_scheduled_sessions,
            self.settings.state_file_path,
        )
        jobs_by_pid: dict[str, Any] = {}
        for job in sorted(
            (j for j in self.scheduler.get_jobs() if j.id.startswith("publish_")),
            key=lambda j: getattr(j, "next_run_time", None) or datetime.max.replace(tzinfo=timezone.utc),
        ):
            pid = job.id[len("publish_"):]
            jobs_by_pid[pid] = job

        ordered_pids: list[str] = list(jobs_by_pid.keys())
        for pid, sess in self.pending_proposals.items():
            if sess.status == "scheduled" and pid not in jobs_by_pid:
                ordered_pids.append(pid)
        for pid in saved_sessions:
            if pid not in jobs_by_pid and pid not in ordered_pids:
                ordered_pids.append(pid)

        entries: list[dict[str, Any]] = []
        for pid in ordered_pids:
            sess = self.pending_proposals.get(pid)
            payload = saved_sessions.get(pid)
            job = jobs_by_pid.get(pid)
            if sess is not None:
                prop = sess.proposal
                file_id = str(sess.file_metadata.get("id", ""))
                file_name = str(sess.file_metadata.get("name", ""))
                media_type = prop.media_type
                promote_in_ads = bool(prop.promote_in_ads)
                publish_to_tiktok = bool(prop.publish_to_tiktok)
                label = (
                    sess.doc_header
                    or sess.existing_doc_header
                    or file_name
                    or prop.short_title
                    or pid
                )
                raw_when = prop.scheduled_time
            elif payload is not None:
                prop_dict = payload.get("proposal") or {}
                file_meta = payload.get("file_metadata") or {}
                file_id = str(file_meta.get("id") or "")
                file_name = str(file_meta.get("name") or "")
                media_type = str(prop_dict.get("media_type") or "")
                promote_in_ads = bool(prop_dict.get("promote_in_ads", False))
                publish_to_tiktok = bool(prop_dict.get("publish_to_tiktok", False))
                label = (
                    str(payload.get("doc_header") or "")
                    or str(payload.get("existing_doc_header") or "")
                    or file_name
                    or str(prop_dict.get("short_title") or "")
                    or pid
                )
                raw_when = str(prop_dict.get("scheduled_time") or "")
            else:
                file_id = ""
                file_name = ""
                media_type = ""
                promote_in_ads = False
                publish_to_tiktok = False
                label = pid
                raw_when = ""

            when_str = "Sin fecha"
            next_run = getattr(job, "next_run_time", None) if job is not None else None
            if next_run is not None:
                when_str = next_run.astimezone(self.settings.tzinfo).strftime("%d/%m %H:%M")
            elif raw_when:
                try:
                    dt = datetime.fromisoformat(raw_when)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=self.settings.tzinfo)
                    when_str = dt.astimezone(self.settings.tzinfo).strftime("%d/%m %H:%M")
                except Exception:
                    when_str = raw_when

            entries.append(
                {
                    "proposal_id": pid,
                    "label": label,
                    "when": when_str,
                    "file_id": file_id,
                    "file_name": file_name,
                    "media_type": media_type,
                    "promote_in_ads": promote_in_ads,
                    "publish_to_tiktok": publish_to_tiktok,
                    "session": sess,
                    "payload": payload,
                }
            )
        return entries

    async def _handle_unschedule_callback(
        self,
        update: Update,
        query: Any,
        proposal_id: str,
    ) -> None:
        session = self.pending_proposals.get(proposal_id)
        if session is None or session.status != "scheduled":
            await query.edit_message_reply_markup(reply_markup=None)
            state_txt = html.escape(session.status) if session is not None else "expirada"
            await self._send_admin_message(
                f"ℹ️ Esta pauta ya no estaba programada (estado: <code>{state_txt}</code>)."
            )
            return

        actor = self._resolve_admin_actor_name(update)
        await self._unschedule_session(
            proposal_id,
            actor=actor,
            fallback_query=query,
        )

    def _record_approval_in_drive_sync(
        self,
        session: ProposalSession,
        scheduled_dt: datetime,
    ) -> tuple[str, str]:
        """Append or update approved proposal in the monthly `Pautas` doc and rename Drive file if new."""
        creds = self.settings.google_application_credentials
        month_folder_id = session.month_folder_id
        file_id = str(session.file_metadata.get("id", ""))
        old_name = str(session.file_metadata.get("name", file_id))
        p = session.proposal

        doc_meta = get_monthly_doc_metadata(month_folder_id, credentials_path=creds)
        latest_guidelines = (
            get_guidelines_text(str(doc_meta["id"]), credentials_path=creds)
            if doc_meta
            else session.guidelines_text
        )
        session.guidelines_text = latest_guidelines

        is_pending_upload = bool(session.file_metadata.get("pending_drive_upload"))
        uploaded_to_drive = False

        if session.is_existing_guideline and session.existing_doc_header:
            doc_header = session.existing_doc_header
            new_filename = old_name
        else:
            doc_header, new_filename = compute_next_numbering_and_filename(
                month_folder_id=month_folder_id,
                guidelines_text=latest_guidelines,
                post_category=p.post_category,
                short_title=p.short_title,
                original_filename=old_name,
                credentials_path=creds,
                is_carousel=_is_carousel_metadata(session.file_metadata),
                is_story=(p.media_type == "STORIES"),
            )

        if is_pending_upload:
            local_raw = str(session.file_metadata.get("local_media_path", "")).strip()
            local_path = Path(local_raw)
            pub_folder_id = resolve_month_publications_folder_id(
                month_folder_id,
                credentials_path=creds,
                create_if_missing=True,
            )
            uploaded_meta = upload_file_to_drive(
                local_path=local_path,
                parent_folder_id=pub_folder_id,
                filename=new_filename,
                mime_type=str(session.file_metadata.get("mimeType") or "video/mp4"),
                credentials_path=creds,
            )
            file_id = str(uploaded_meta["id"])
            new_filename = str(uploaded_meta.get("name", new_filename))
            session.file_metadata["id"] = file_id
            session.file_metadata["name"] = new_filename
            session.file_metadata.pop("pending_drive_upload", None)
            session.file_metadata.pop("local_media_path", None)
            uploaded_to_drive = True
            try:
                local_path.unlink(missing_ok=True)
            except OSError:
                pass

        if doc_meta:
            ads_detail = p.ads_recommendation.strip()
            if p.promote_in_ads and p.ads_daily_budget_usd > 0:
                if "$" not in ads_detail and "/día" not in ads_detail:
                    ads_detail = (
                        f"${p.ads_daily_budget_usd:.2f}/día × {p.ads_duration_days} días — "
                        f"{ads_detail}"
                    )
            entry_lines = format_guideline_entry_lines(
                doc_header=doc_header,
                scheduled_dt=scheduled_dt,
                promote_in_ads=p.promote_in_ads,
                ads_recommendation=ads_detail,
                hook_title=p.hook_title,
                caption=p.caption,
                hashtags=p.hashtags,
                has_keyword_cta=p.has_keyword_cta,
                keyword=p.keyword,
                target_link=p.target_link,
                dm_message=p.dm_message,
                public_reply_text=p.public_reply_text,
                is_story=(p.media_type == "STORIES"),
            )
            if session.is_existing_guideline and session.existing_doc_header:
                update_entry_in_monthly_doc(
                    doc_id=str(doc_meta["id"]),
                    target_header=session.existing_doc_header,
                    new_entry_lines=entry_lines,
                    credentials_path=creds,
                )
            else:
                append_entry_to_monthly_doc(
                    doc_id=str(doc_meta["id"]),
                    entry_lines=entry_lines,
                    credentials_path=creds,
                )

            try:
                tz = self._get_reference_now().tzinfo
                written_entries = parse_guidelines_entries(
                    "\n".join(entry_lines),
                    default_tz=tz,
                )
                if written_entries:
                    baseline_entries = parse_guidelines_entries(
                        latest_guidelines,
                        default_tz=tz,
                    )
                    upsert_guideline_entry_snapshot(
                        month_folder_id,
                        written_entries[0],
                        self.settings.state_file_path,
                        baseline_entries=baseline_entries,
                    )
            except Exception as snap_exc:
                logger.debug("No se pudo actualizar snapshot tras escribir Pautas: %s", snap_exc)

        if uploaded_to_drive:
            final_name = new_filename
        elif session.is_existing_guideline or not file_id or new_filename == old_name:
            final_name = old_name
        else:
            final_name = rename_drive_file(
                file_id=file_id,
                new_name=new_filename,
                credentials_path=creds,
            )

        if doc_meta:
            try:
                reseq = resequence_month_guidelines_and_drive(
                    month_folder_id,
                    credentials_path=creds,
                    state_path=self.settings.state_file_path,
                )
                header_map: dict[str, str] = reseq.get("header_map") or {}
                drive_renames: list[tuple[str, str, str]] = reseq.get("drive_renames") or []
                clean_curr_hdr = _strip_published_marker(doc_header)
                if clean_curr_hdr in header_map:
                    doc_header = header_map[clean_curr_hdr]
                for rfid, _, rfinal in drive_renames:
                    if rfid == file_id:
                        final_name = rfinal
                    for other_sess in self.pending_proposals.values():
                        if str(other_sess.file_metadata.get("id", "")) == rfid:
                            other_sess.file_metadata["name"] = rfinal
                for other_sess in self.pending_proposals.values():
                    if other_sess.month_folder_id != month_folder_id:
                        continue
                    ohdr = _strip_published_marker(other_sess.doc_header or other_sess.existing_doc_header)
                    if ohdr and ohdr in header_map:
                        new_ohdr = header_map[ohdr]
                        if other_sess.doc_header:
                            other_sess.doc_header = new_ohdr
                        if other_sess.existing_doc_header:
                            other_sess.existing_doc_header = new_ohdr
            except Exception as reseq_exc:
                logger.debug("No se pudo resecuenciar orden cronológico tras aprobar: %s", reseq_exc)

        return doc_header, final_name

    async def handle_admin_text(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Evaluate admin change requests critically, explain alternatives, and obey insistence."""
        if not self._is_authorized_admin(update):
            return

        message = update.effective_message
        if message is None or not message.text:
            return
        chat_id = update.effective_chat.id if update.effective_chat else self.settings.telegram_admin_chat_id
        actor = self._resolve_admin_actor_name(update)

        pending_refine_id = self.awaiting_ig_refine_by_chat.pop(chat_id, None)
        if pending_refine_id:
            ig_session = self.pending_ig_interactions.get(pending_refine_id)
            if ig_session is None or ig_session.status != "pending":
                await message.reply_text(
                    "ℹ️ Esa interacción ya fue respondida o descartada por otro administrador."
                )
                return
            instruction = message.text.strip()
            if not instruction:
                await message.reply_text("⚠️ La instrucción está vacía. Intenta de nuevo.")
                return
            await message.reply_text("🤖 Refinando las opciones con tu indicación...")
            refined: IgReplySuggestions = await asyncio.to_thread(
                generate_ig_reply_suggestions,
                interaction_type="DM" if ig_session.interaction_type == "DM" else "COMMENT",
                sender_label=ig_session.sender_label,
                message_text=ig_session.message_text,
                post_context=ig_session.post_context,
                previous_options=ig_session.suggested_replies,
                admin_instruction=instruction,
                api_key=self.settings.gemini_api_key,
                model=self.settings.gemini_model,
            )
            ig_session.suggested_replies = list(refined.options)
            ig_session.reasoning = refined.intent_summary
            await self._sync_ig_interaction_cards(ig_session)
            await message.reply_text(
                "✅ Opciones actualizadas arriba según tu indicación. Pulsa el botón de la opción que prefieras o vuelve a refinar."
            )
            return

        pending_ig_id = self.awaiting_ig_reply_by_chat.pop(chat_id, None)
        if pending_ig_id is None and self.awaiting_ig_reply_id:
            pending_ig_id = self.awaiting_ig_reply_id
        if pending_ig_id:
            if self.awaiting_ig_reply_id == pending_ig_id:
                self.awaiting_ig_reply_id = None
            ig_session = self.pending_ig_interactions.get(pending_ig_id)
            if ig_session is None or ig_session.status != "pending":
                await message.reply_text(
                    "ℹ️ Esa interacción ya fue respondida o descartada por otro administrador."
                )
                return
            custom_reply = message.text.strip()
            if not custom_reply:
                await message.reply_text("⚠️ El texto de respuesta está vacío. Intenta de nuevo.")
                return
            await self._send_ig_interaction_reply(
                ig_session,
                custom_reply,
                actor_name=actor,
                reply_message=message,
            )
            return

        dm_edit_proposal_id = self.awaiting_dm_edit_by_chat.pop(chat_id, None)
        if dm_edit_proposal_id:
            session = self.pending_proposals.get(dm_edit_proposal_id)
            if session is None or session.status != "pending":
                await message.reply_text("ℹ️ Esa propuesta ya no está pendiente de edición.")
                return
            raw_dm = message.text.strip()
            if raw_dm.lower() in {"cancelar", "/cancel", "salir"}:
                await message.reply_text("❎ Edición de mensaje DM cancelada.")
                return
            if not raw_dm:
                self.awaiting_dm_edit_by_chat[chat_id] = dm_edit_proposal_id
                await message.reply_text("⚠️ El mensaje DM está vacío. Envía el texto que deseas usar.")
                return

            prev_dm = session.proposal.dm_message
            session.proposal.dm_message = ensure_dm_website_cta(
                raw_dm,
                self.settings.website_url,
            )
            if not session.proposal.has_keyword_cta:
                session.proposal.has_keyword_cta = True
            if not session.proposal.keyword.strip():
                title_tokens = re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+", session.proposal.short_title or "")
                session.proposal.keyword = (title_tokens[-1] if title_tokens else "INFO").upper()
            existing_link = session.proposal.target_link.strip()
            if not existing_link or existing_link not in raw_dm:
                session.proposal.target_link = self.settings.website_url

            learned = await self._record_dm_learning_if_changed(
                session,
                previous_dm=prev_dm,
                feedback=f"Edición directa de {actor} para el DM de '{session.proposal.short_title}'",
            )
            await self._sync_proposal_cards(
                session,
                header=f"🔄 Propuesta anterior reemplazada por edición de DM ({actor})",
                reply_markup=None,
            )
            ai_note = f"Mensaje DM actualizado exactamente con el texto de {actor}."
            if learned:
                ai_note += "\n🧠 Guardé este ejemplo en memoria para que las futuras propuestas generen DMs más acordes a tu estilo."
            await self._send_session_card(
                session,
                header=f"✉️ Mensaje DM actualizado por {actor}",
                ai_note=ai_note,
                reply_markup=self._build_session_keyboard(session),
            )
            return

        proposal_id = self.awaiting_feedback_by_chat.pop(chat_id, None) or self.awaiting_feedback_proposal_id
        if not proposal_id or proposal_id not in self.pending_proposals:
            await message.reply_text(
                "ℹ️ No hay ninguna edición pendiente. Usa /resumen para ver tus pendientes, /check para buscar archivos nuevos, /pautas para pautas sin publicar o /status para ver la cola programada."
            )
            return

        session = self.pending_proposals[proposal_id]
        if session.status != "pending":
            if self.awaiting_feedback_proposal_id == proposal_id:
                self.awaiting_feedback_proposal_id = None
            await message.reply_text(
                f"ℹ️ La propuesta ya cambió de estado ({session.status})."
            )
            return

        feedback = message.text.strip()
        if self.awaiting_feedback_proposal_id == proposal_id:
            self.awaiting_feedback_proposal_id = None
        session.last_feedback = feedback
        session.revision_history.append(f"[{actor}]: {feedback}")
        await message.reply_text("🧠 Analizando tu solicitud con criterio estratégico...")

        try:
            try:
                latest_guidelines = await asyncio.to_thread(
                    get_monthly_guidelines,
                    session.month_folder_id,
                    self.settings.google_application_credentials,
                )
                session.guidelines_text = latest_guidelines
            except Exception as exc:
                logger.warning(
                    "No se pudieron refrescar pautas del mes en edición; usando caché: %s",
                    exc,
                )

            prev_dm = session.proposal.dm_message
            dm_learning_ctx = await asyncio.to_thread(self._load_dm_learning_context_sync)
            resources_ctx = await asyncio.to_thread(self._load_resources_context_sync)
            revision: RevisionResult = await asyncio.to_thread(
                revise_post_proposal,
                session.guidelines_text,
                session.file_metadata,
                session.proposal,
                feedback,
                self._get_reference_now(),
                self.settings.gemini_api_key,
                self.settings.gemini_model,
                False,
                session.revision_history,
                None,
                dm_learning_ctx,
                self.settings.website_url,
                resources_ctx,
                requester_name=actor,
            )
            session.proposal = revision.proposal
            learned = await self._record_dm_learning_if_changed(
                session,
                previous_dm=prev_dm,
                feedback=feedback,
            )

            await self._sync_proposal_cards(
                session,
                header=f"🔄 Propuesta anterior reemplazada por revisión de {actor}",
                reply_markup=None,
            )

            is_alternative = revision.ai_assessment == "ALTERNATIVE_SUGGESTED"
            header = (
                f"💡 Alternativa estratégica sugerida (para {actor})"
                if is_alternative
                else f"✏️ Propuesta actualizada (por {actor})"
            )
            note = revision.reasoning_message
            if learned:
                note = f"{note}\n🧠 Aprendí de tu edición en el DM para futuras propuestas.".strip()
            await self._send_session_card(
                session,
                header=header,
                ai_note=note,
                reply_markup=self._build_session_keyboard(
                    session,
                    show_force_apply=is_alternative,
                ),
            )
        except Exception as exc:
            logger.exception("Error reescribiendo propuesta %s: %s", proposal_id, exc)
            self.awaiting_feedback_proposal_id = proposal_id
            self.awaiting_feedback_by_chat[chat_id] = proposal_id
            await self.notify_error(
                f"No se pudo evaluar/reescribir la propuesta: {exc}\n"
                "Puedes enviar nuevamente tus instrucciones de cambio."
            )

    async def execute_publication(self, proposal_id: str) -> None:
        """Run Drive temp link -> IG publish -> Meta Ads (if approved) -> Drive revoke & mark PUBLISHED."""
        session = self.pending_proposals.get(proposal_id)
        if session is None:
            logger.error("No se encontró ProposalSession para proposal_id=%s", proposal_id)
            return

        file_id = session.file_metadata["id"]
        file_name = str(session.file_metadata.get("name", file_id))
        is_carousel = _is_carousel_metadata(session.file_metadata)
        is_video = _is_video_metadata(session.file_metadata)
        proposal = session.proposal
        session.status = "publishing"
        await self._clear_session_reply_markups(session)

        meta_token = await asyncio.to_thread(self._get_effective_meta_token)
        temp_links: list[tuple[str, TempPublicLink]] = []
        media_id: str | None = None

        try:
            logger.info("Iniciando flujo de publicación para '%s' (%s)...", file_name, file_id)
            location_label = ""
            location_id = ""
            if proposal.media_type != "STORIES":
                location_label = await asyncio.to_thread(
                    get_next_location_label,
                    advance=False,
                    state_path=self.settings.state_file_path,
                )
                location_id = await resolve_instagram_location_id(
                    access_token=meta_token,
                    location_name=location_label,
                    override_id=self.settings.meta_location_id_ca,
                    state_path=self.settings.state_file_path,
                )

            if is_carousel:
                carousel_items = list(session.file_metadata.get("carousel_items") or [])
                if len(carousel_items) < 2:
                    raise RuntimeError(
                        f"El carrusel '{file_name}' necesita al menos 2 archivos válidos."
                    )
                carousel_payload: list[tuple[str, bool]] = []
                for slide_meta in carousel_items:
                    slide_id = str(slide_meta.get("id", ""))
                    if not slide_id:
                        continue
                    slide_link = await asyncio.to_thread(
                        set_temp_public_link,
                        slide_id,
                        self.settings.google_application_credentials,
                    )
                    temp_links.append((slide_id, slide_link))
                    carousel_payload.append((slide_link.url, _is_video_metadata(slide_meta)))

                media_id = await publish_carousel_to_instagram(
                    ig_user_id=self.settings.ig_user_id,
                    access_token=meta_token,
                    media_items=carousel_payload,
                    caption=proposal.full_instagram_caption,
                    location_id=location_id,
                    file_id=file_id,
                    has_keyword_cta=proposal.has_keyword_cta,
                    keyword=proposal.keyword,
                    target_link=proposal.target_link,
                    public_reply_text=proposal.public_reply_text,
                    dm_message=proposal.dm_message,
                    state_path=self.settings.state_file_path,
                )
            else:
                link_info = await asyncio.to_thread(
                    set_temp_public_link,
                    file_id,
                    self.settings.google_application_credentials,
                )
                temp_links.append((file_id, link_info))

                media_id = await publish_to_instagram(
                    ig_user_id=self.settings.ig_user_id,
                    access_token=meta_token,
                    media_url=link_info.url,
                    media_type=proposal.media_type,
                    caption=proposal.full_instagram_caption,
                    is_video=is_video,
                    location_id=location_id,
                    file_id=file_id,
                    has_keyword_cta=proposal.has_keyword_cta,
                    keyword=proposal.keyword,
                    target_link=proposal.target_link,
                    public_reply_text=proposal.public_reply_text,
                    dm_message=proposal.dm_message,
                    state_path=self.settings.state_file_path,
                )

            if proposal.media_type != "STORIES" and location_label:
                await asyncio.to_thread(
                    get_next_location_label,
                    advance=True,
                    state_path=self.settings.state_file_path,
                )

            ads_summary = "No requerida (orgánico)"
            if proposal.promote_in_ads:
                if self.settings.meta_ad_account_id:
                    try:
                        ad_res = await promote_instagram_post(
                            access_token=meta_token,
                            ig_user_id=self.settings.ig_user_id,
                            ad_account_id=self.settings.meta_ad_account_id,
                            ig_media_id=media_id,
                            post_name=proposal.short_title or file_name,
                            daily_budget_usd=proposal.ads_daily_budget_usd,
                            duration_days=proposal.ads_duration_days,
                            target_link=proposal.target_link,
                            saved_audience_name=self.settings.meta_saved_audience_name,
                            dsa_beneficiary=self.settings.meta_ads_beneficiary,
                            dsa_payor=self.settings.meta_ads_payor,
                        )
                        ads_summary = (
                            f"Activa (Campaign={ad_res.campaign_id}, Ad={ad_res.ad_id}, "
                            f"${ad_res.daily_budget_usd:.2f}/día × {ad_res.duration_days} días | "
                            f"{ad_res.audience_used} | Pago: {ad_res.payment_method_summary})"
                        )
                    except MetaAdsError as ads_exc:
                        logger.error(
                            "Publicación IG exitosa (%s), pero falló promoción Meta Ads: %s",
                            media_id,
                            ads_exc,
                        )
                        ads_summary = f"⚠️ Error creando campaña: {ads_exc}"
                else:
                    try:
                        accounts = await list_accessible_ad_accounts(meta_token)
                        acc_str = ", ".join(
                            f"{a.get('id')} ({a.get('name')})" for a in accounts
                        ) or "ninguna"
                    except Exception:
                        acc_str = "no detectadas"
                    ads_summary = (
                        "⚠️ Recomendada, pero falta META_AD_ACCOUNT_ID en .env "
                        f"(cuentas disponibles: {acc_str})"
                    )

            tiktok_summary = "Omitido (no aplica o desactivado)"
            if is_video and not is_carousel and proposal.publish_to_tiktok:
                if self.settings.tiktok_enabled:
                    temp_tt_path: Path | None = None
                    try:
                        temp_tt_path = await asyncio.to_thread(
                            download_drive_file_to_temp,
                            file_id,
                            file_name,
                            self.settings.google_application_credentials,
                        )
                        tt_res = await publish_video_to_tiktok(
                            video_path=temp_tt_path,
                            caption=proposal.full_tiktok_caption,
                            client_key=self.settings.tiktok_client_key,
                            client_secret=self.settings.tiktok_client_secret,
                            refresh_token=self.settings.tiktok_refresh_token,
                            access_token=self.settings.tiktok_access_token,
                            publish_mode=self.settings.tiktok_publish_mode,
                            privacy_level=self.settings.tiktok_privacy_level,
                            state_path=self.settings.state_file_path,
                        )
                        tiktok_summary = (
                            f"Publicado orgánico (mode={tt_res.mode}, status={tt_res.status}, "
                            f"publish_id={tt_res.publish_id})"
                        )
                    except (TikTokPublisherError, Exception) as tt_exc:
                        logger.error(
                            "Publicación IG exitosa (%s), pero falló subida orgánica a TikTok: %s",
                            media_id,
                            tt_exc,
                        )
                        tiktok_summary = f"⚠️ Error en TikTok (IG sí se publicó): {tt_exc}"
                    finally:
                        if temp_tt_path is not None:
                            temp_tt_path.unlink(missing_ok=True)
                else:
                    tiktok_summary = "Pendiente de configurar TIKTOK_* en .env (solo orgánico)"

            for target_file_id, temp_link in temp_links:
                await asyncio.to_thread(
                    revoke_public_permission,
                    target_file_id,
                    temp_link.permission_id,
                    self.settings.google_application_credentials,
                )
            await asyncio.to_thread(
                mark_drive_file_published,
                file_id,
                self.settings.google_application_credentials,
            )

            session.status = "published"
            await asyncio.to_thread(
                mark_file_state,
                file_id,
                "PUBLISHED",
                {
                    "name": file_name,
                    "ig_media_id": media_id,
                    "published_at": datetime.now(timezone.utc).isoformat(),
                    "ads_summary": ads_summary,
                    "tiktok_summary": tiktok_summary,
                },
                self.settings.state_file_path,
            )
            header_to_mark = session.doc_header or session.existing_doc_header
            if header_to_mark:
                await asyncio.to_thread(
                    mark_guideline_header_published,
                    header_to_mark,
                    session.month_folder_id,
                    file_id,
                    self.settings.state_file_path,
                )
                if session.month_folder_id:
                    try:
                        await asyncio.to_thread(
                            mark_entry_published_in_monthly_doc,
                            session.month_folder_id,
                            header_to_mark,
                            self.settings.google_application_credentials,
                        )
                        await asyncio.to_thread(
                            mark_guideline_snapshot_published,
                            session.month_folder_id,
                            header_to_mark,
                            self.settings.state_file_path,
                        )
                    except Exception as doc_mark_exc:
                        logger.warning(
                            "Publicación exitosa en IG, pero no se pudo marcar [PUBLICADO] en Pautas (%s): %s",
                            header_to_mark,
                            doc_mark_exc,
                        )
            await asyncio.to_thread(
                remove_scheduled_session,
                proposal_id,
                self.settings.state_file_path,
            )

            dm_summary = (
                f"Activa en webhook (keyword={proposal.keyword}"
                + (", con mensaje DM personalizado)" if proposal.dm_message.strip() else ")")
                if proposal.has_keyword_cta
                else "No requerida (sin palabra clave)"
            )
            loc_line = (
                f"📍 <b>Ubicación (IG):</b> {html.escape(location_label)}"
                + (" (aplicada)\n" if location_id else " (pendiente de location_id)\n")
                if location_label
                else ""
            )
            await self._send_admin_message(
                "🎉 <b>¡Publicación completada con éxito!</b>\n\n"
                f"📁 <b>Archivo:</b> <code>{html.escape(file_name)}</code>\n"
                f"📸 <b>IG Media ID:</b> <code>{html.escape(media_id)}</code>\n"
                + loc_line
                + f"📣 <b>Meta Ads (IG):</b> {html.escape(ads_summary)}\n"
                f"🎵 <b>TikTok (Orgánico):</b> {html.escape(tiktok_summary)}\n"
                f"🤖 <b>Auto-DM / Replies (IG):</b> {html.escape(dm_summary)}\n"
                "🔒 <b>Drive:</b> Permiso público revocado y marcado como <code>PUBLISHED</code>."
            )
            logger.info("Flujo completo finalizado para '%s' (media_id=%s).", file_name, media_id)

        except Exception as exc:
            logger.exception("Fallo en execute_publication para '%s': %s", file_name, exc)
            session.status = "failed"

            for target_file_id, temp_link in temp_links:
                try:
                    await asyncio.to_thread(
                        revoke_public_permission,
                        target_file_id,
                        temp_link.permission_id,
                        self.settings.google_application_credentials,
                    )
                except Exception as revoke_exc:
                    logger.error(
                        "No se pudo revocar permiso %s tras fallo en '%s': %s",
                        temp_link.permission_id,
                        file_name,
                        revoke_exc,
                    )

            await asyncio.to_thread(
                mark_file_state,
                file_id,
                "FAILED",
                {"name": file_name, "error": str(exc)},
                self.settings.state_file_path,
            )
            await asyncio.to_thread(
                remove_scheduled_session,
                proposal_id,
                self.settings.state_file_path,
            )
            await self.notify_error(
                f"Falló la publicación de '{file_name}' ({file_id}).\n"
                f"Permiso público revocado (si aplicaba). Error:\n{exc}"
            )

    async def _render_pautas_list_and_send(
        self,
        *,
        status_note: str = "",
        show_all: bool = False,
    ) -> None:
        now = self._get_reference_now()
        year_str = now.strftime("%Y")
        month_str = now.strftime("%m")
        creds = self.settings.google_application_credentials

        resolution = await asyncio.to_thread(
            ensure_current_month_folder,
            self.settings.drive_root_folder_id,
            year_str,
            month_str,
            creds,
            False,
        )
        if not resolution.folder_id:
            await self._send_admin_message(
                f"ℹ️ No existe todavía la carpeta <code>{year_str}/{month_str}</code> en Google Drive."
            )
            return

        month_folder_id = resolution.folder_id
        guidelines_text = await asyncio.to_thread(
            get_monthly_guidelines,
            month_folder_id,
            creds,
        )
        month_files = await asyncio.to_thread(
            list_month_media_files,
            month_folder_id,
            creds,
        )
        recent_ig = await fetch_recent_instagram_media(
            ig_user_id=self.settings.ig_user_id,
            access_token=self._get_effective_meta_token(),
            limit=50,
        )
        all_items = await asyncio.to_thread(
            inspect_guidelines,
            guidelines_text,
            month_files,
            self.settings.state_file_path,
            recent_ig,
            self._active_scheduler_file_ids(),
            now,
        )

        self.cached_pautas_month_folder_id = month_folder_id
        self.cached_pautas_guidelines_text = guidelines_text
        self.cached_pautas_show_all = show_all
        self.cached_unpublished_pautas = {}

        if not all_items:
            await self._send_admin_message(
                f"ℹ️ El documento <code>Pautas</code> de <code>{year_str}/{month_str}</code> todavía no tiene pautas registradas."
            )
            return

        unpublished = [item for item in all_items if not item.is_published]
        published_items = [item for item in all_items if item.is_published]
        display_items = all_items if show_all else unpublished

        if not display_items:
            published_names = "\n".join(
                f"• ✅ <b>{html.escape(it.entry.header)}</b> <i>({html.escape(it.published_reason or 'Publicada')})</i>"
                for it in published_items
            )
            await self._send_long_html_message(
                f"✅ Todas las pautas registradas en el documento de <code>{year_str}/{month_str}</code> ({len(all_items)}) "
                "ya aparecen publicadas:\n\n"
                f"{published_names}\n\n"
                "Si quieres revisar, editar o reabrir alguna, pulsa <b>Ver todas las del Doc</b>.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                f"👁️ Ver todas las del Doc ({len(all_items)})",
                                callback_data="pauta_show_all:1",
                            )
                        ],
                        [InlineKeyboardButton("🔄 Actualizar lista", callback_data="pauta_refresh:list")],
                    ]
                ),
            )
            return

        title_line = (
            f"📄 <b>Todas las pautas en {year_str}/{month_str} ({len(all_items)})</b>"
            if show_all
            else f"📋 <b>Pautas sin publicar en {year_str}/{month_str} ({len(unpublished)} de {len(all_items)} en el Doc)</b>"
        )
        lines = [title_line]
        if status_note:
            lines.append(f"<i>{html.escape(status_note)}</i>")
        lines.append(
            "Selecciona una pauta para verla, mover su fecha/hora, actualizar su caption o programarla:\n"
        )

        keyboard_rows: list[list[InlineKeyboardButton]] = []
        for idx, item in enumerate(display_items):
            key = f"p{idx}"
            self.cached_unpublished_pautas[key] = item
            entry = item.entry
            file_label = (
                str(item.drive_file.get("name", ""))
                if item.drive_file
                else "Sin archivo en Drive"
            )
            if item.is_published:
                badge = "🗑️ Descartada" if item.local_status == "DISCARDED" else "✅ Publicada"
                btn_icon = "🗑️" if item.local_status == "DISCARDED" else "✅"
            elif item.has_active_job:
                badge = "🕒 En cola"
                btn_icon = "🕒"
            elif item.is_overdue:
                badge = "⏰ Atrasada"
                btn_icon = "⏰"
            elif item.drive_file is None:
                badge = "⚠️ Sin archivo"
                btn_icon = "⚠️"
            else:
                badge = "📅 Pendiente"
                btn_icon = "📌"

            when_parts = [p for p in (entry.fecha_raw, entry.horario_raw) if p]
            when_str = " ".join(when_parts) if when_parts else "Sin fecha"
            drive_fid = str(item.drive_file.get("id", "")) if item.drive_file else ""
            file_link = (
                _drive_file_link_html(drive_fid, file_label)
                if item.drive_file
                else html.escape(file_label)
            )
            lines.append(
                f"• <b>{html.escape(entry.header)}</b> [{badge}]\n"
                f"  📁 {file_link} | 🕒 {html.escape(when_str)}"
            )

            short_btn = f"{btn_icon} {entry.header}"
            if item.drive_file:
                short_btn += f" ({file_label})"
            keyboard_rows.append(
                [
                    InlineKeyboardButton(
                        short_btn[:60],
                        callback_data=f"pauta_open:{key}",
                    )
                ]
            )

        if not show_all and published_items:
            omitted_summary = ", ".join(
                html.escape(it.entry.header.split("[")[0].strip()) for it in published_items
            )
            lines.append(
                f"\n✅ <b>Omitidas por ya publicadas ({len(published_items)}):</b> <i>{omitted_summary}</i>\n"
                "Pulsa <b>Ver todas las del Doc</b> si necesitas inspeccionar o reabrir alguna."
            )

        footer_row: list[InlineKeyboardButton] = []
        if show_all:
            footer_row.append(
                InlineKeyboardButton(
                    f"📋 Solo sin publicar ({len(unpublished)})",
                    callback_data="pauta_list:open",
                )
            )
            refresh_cb = "pauta_refresh:all"
        else:
            if published_items:
                footer_row.append(
                    InlineKeyboardButton(
                        f"👁️ Ver todas las del Doc ({len(all_items)})",
                        callback_data="pauta_show_all:1",
                    )
                )
            refresh_cb = "pauta_refresh:list"
        footer_row.append(InlineKeyboardButton("🔄 Actualizar", callback_data=refresh_cb))
        keyboard_rows.append(footer_row)
        await self._send_long_html_message(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(keyboard_rows),
        )

    def _format_guideline_detail_html(self, key: str, item: UnpublishedGuidelineItem) -> str:
        entry = item.entry
        file_name = (
            str(item.drive_file.get("name", ""))
            if item.drive_file
            else "⚠️ No encontrado en Drive"
        )
        if item.is_published:
            prefix = "🗑️ Descartada" if item.local_status == "DISCARDED" else "✅ Publicada"
            reason = f" ({item.published_reason})" if item.published_reason else ""
            status_label = f"{prefix}{reason}"
        elif item.is_overdue:
            status_label = "⏰ Atrasada (fecha en Pautas ya pasó)"
        elif item.has_active_job:
            status_label = "🕒 En cola del agente"
        else:
            status_label = "📅 Pendiente"
        raw_tags = entry.hashtags.split()
        norm_tags = normalize_hashtags(entry.hashtags, max_count=MAX_INSTAGRAM_HASHTAGS)
        tag_warn = (
            f" <i>(⚠️ En el doc hay {len(raw_tags)}; se recortará a {MAX_INSTAGRAM_HASHTAGS})</i>"
            if len(raw_tags) > MAX_INSTAGRAM_HASHTAGS
            else ""
        )
        when_str = " ".join(p for p in (entry.fecha_raw, entry.horario_raw) if p) or "Sin fecha"
        dm_block = ""
        if entry.has_keyword_cta and entry.keyword:
            dm_block = (
                f"\n🔑 <b>Palabra clave DM:</b> <code>{html.escape(entry.keyword)}</code>"
                + (f"\n🔗 <b>Enlace DM:</b> {html.escape(entry.target_link)}" if entry.target_link else "")
                + (f"\n✉️ <b>Mensaje DM:</b> <i>{html.escape(entry.dm_message)}</i>" if entry.dm_message else "")
            )

        file_fid = str(item.drive_file.get("id", "")) if item.drive_file else ""
        file_display_html = (
            _drive_file_link_html(file_fid, file_name)
            if item.drive_file
            else f"<code>{html.escape(file_name)}</code>"
        )
        text = (
            f"📌 <b>{html.escape(entry.header)}</b>\n\n"
            f"📊 <b>Estado:</b> {status_label}\n"
            f"📁 <b>Archivo Drive:</b> {file_display_html}\n"
            f"🕒 <b>Fecha/Hora actual:</b> <code>{html.escape(when_str)}</code>\n"
            f"📣 <b>Meta Ads:</b> {html.escape(entry.ads_raw or 'Orgánico')}\n"
            f"🎯 <b>Gancho / Título:</b> {html.escape(entry.hook_title or 'N/A')}"
            f"{dm_block}\n\n"
            f"📝 <b>Caption actual:</b>\n{html.escape(entry.caption or 'N/A')}\n\n"
            f"🏷️ <b>Hashtags:</b> {html.escape(norm_tags or entry.hashtags or 'Ninguno')}{tag_warn}"
        )
        if len(text) > TELEGRAM_MAX_MESSAGE_LENGTH:
            text = text[: TELEGRAM_MAX_MESSAGE_LENGTH - 10] + "..."
        return text

    async def _handle_pauta_callback(
        self,
        update: Update,
        query: Any,
        action: str,
        target_id: str,
    ) -> None:
        chat_id = (
            update.effective_chat.id
            if update.effective_chat
            else self.settings.telegram_admin_chat_id
        )
        actor = self._resolve_admin_actor_name(update)
        if action == "pauta_show_all":
            try:
                await self._render_pautas_list_and_send(show_all=True)
            except Exception as exc:
                logger.exception("Error listando todas las pautas: %s", exc)
                await self.notify_error(f"Error consultando pautas del Doc: {exc}")
            return

        if action in {"pauta_refresh", "pauta_list"}:
            want_all = (
                target_id == "all"
                or (target_id == "back" and getattr(self, "cached_pautas_show_all", False))
            )
            try:
                await self._render_pautas_list_and_send(show_all=want_all)
            except Exception as exc:
                logger.exception("Error listando pautas sin publicar: %s", exc)
                await self.notify_error(f"Error consultando pautas sin publicar: {exc}")
            return

        item = self.cached_unpublished_pautas.get(target_id)
        if item is None:
            await self._send_admin_message(
                "⚠️ La lista de pautas expiró. Ejecuta /pautas nuevamente para refrescarla."
            )
            return

        entry = item.entry
        if action == "pauta_open":
            rows: list[list[InlineKeyboardButton]] = []
            if item.is_published:
                rows.append(
                    [
                        InlineKeyboardButton(
                            "♻️ Reabrir (pasar a pendiente)",
                            callback_data=f"pauta_reopen:{target_id}",
                        )
                    ]
                )
                rows.append(
                    [
                        InlineKeyboardButton(
                            "⬅️ Volver a lista",
                            callback_data="pauta_list:back",
                        )
                    ]
                )
                await self._send_admin_message(
                    text=self._format_guideline_detail_html(target_id, item),
                    reply_markup=InlineKeyboardMarkup(rows),
                )
                return

            if item.drive_file is not None:
                rows.append(
                    [
                        InlineKeyboardButton(
                            "✏️ Editar pauta (fecha, Meta Ads, caption, DM...)",
                            callback_data=f"pauta_edit:{target_id}",
                        )
                    ]
                )
                if item.has_active_job:
                    rows.append(
                        [
                            InlineKeyboardButton(
                                "🛑 Cancelar programación",
                                callback_data=f"pauta_unschedule:{target_id}",
                            )
                        ]
                    )
                else:
                    sched_label = (
                        "🚀 Publicar ahora (con esta pauta)"
                        if item.is_overdue or entry.scheduled_dt is None
                        else "🚀 Programar en su fecha"
                    )
                    rows.append(
                        [
                            InlineKeyboardButton(
                                sched_label,
                                callback_data=f"pauta_schedule:{target_id}",
                            )
                        ]
                    )
            rows.append(
                [
                    InlineKeyboardButton(
                        "☑️ Marcar como ya publicada",
                        callback_data=f"pauta_mark_pub:{target_id}",
                    ),
                    InlineKeyboardButton(
                        "⬅️ Volver a lista",
                        callback_data="pauta_list:back",
                    ),
                ]
            )
            await self._send_admin_message(
                text=self._format_guideline_detail_html(target_id, item),
                reply_markup=InlineKeyboardMarkup(rows),
            )
            return

        if action == "pauta_reopen":
            fid = str(item.drive_file["id"]) if item.drive_file else ""
            fname = str(item.drive_file.get("name", "")) if item.drive_file else ""
            doc_header = await self._reopen_guideline_and_drive(
                month_folder_id=self.cached_pautas_month_folder_id,
                doc_header=_strip_published_marker(entry.header),
                file_id=fid,
                file_name=fname,
            )
            item.is_published = False
            item.published_reason = ""
            item.local_status = "ALREADY_IN_GUIDELINES" if doc_header else "PENDING_APPROVAL"
            item.entry.is_marked_published = False
            item.entry.header = _strip_published_marker(item.entry.header)
            reopen_rows: list[list[InlineKeyboardButton]] = []
            if item.drive_file is not None:
                reopen_rows.append(
                    [
                        InlineKeyboardButton(
                            "✏️ Editar pauta ahora",
                            callback_data=f"pauta_edit:{target_id}",
                        )
                    ]
                )
            reopen_rows.append(
                [
                    InlineKeyboardButton(
                        "📋 Ver pautas sin publicar",
                        callback_data="pauta_list:open",
                    )
                ]
            )
            await self._send_admin_message(
                text=(
                    f"♻️ <b>Reabierta por {html.escape(actor)}:</b> {html.escape(doc_header or entry.header)}\n\n"
                    "Ya volvió a estado pendiente (sin <code>[PUBLICADO]</code>)."
                ),
                reply_markup=InlineKeyboardMarkup(reopen_rows),
            )
            return

        if action == "pauta_edit":
            if item.drive_file is None:
                await self._send_admin_message(
                    f"⚠️ No hay archivo multimedia vinculado en Drive para <b>{html.escape(entry.header)}</b>."
                )
                return
            session = self._build_session_from_guideline(
                item=item,
                month_folder_id=self.cached_pautas_month_folder_id,
                guidelines_text=self.cached_pautas_guidelines_text,
            )
            self.pending_proposals[session.proposal_id] = session
            self.awaiting_dm_edit_by_chat.pop(chat_id, None)
            self.awaiting_feedback_proposal_id = session.proposal_id
            self.awaiting_feedback_by_chat[chat_id] = session.proposal_id
            file_name = str(item.drive_file.get("name", entry.header))
            note = (
                "Esta pauta está actualmente en cola; al aprobar tus cambios se reemplazará la programación anterior sin duplicados."
                if item.has_active_job
                else "Escribe cualquier cambio que necesites o usa los botones de la tarjeta."
            )
            await self._send_session_card(
                session,
                header=f"✏️ Editando {entry.header}",
                ai_note=note,
                reply_markup=self._build_session_keyboard(session),
            )
            await self._send_admin_message(
                f"✏️ Editando <b>{html.escape(entry.header)}</b> (<code>{html.escape(file_name)}</code>).\n\n"
                "Escribe qué deseas cambiar (por ejemplo: <i>'Muévelo para el viernes a las 19:00, "
                "activa Meta Ads de $5/día por 4 días, actualiza el caption o cambia el mensaje DM'</i>)."
            )
            return

        if action == "pauta_unschedule":
            if item.drive_file is None:
                await self._send_admin_message(
                    f"⚠️ No hay archivo en Drive vinculado para <b>{html.escape(entry.header)}</b>."
                )
                return
            file_id = str(item.drive_file["id"])
            file_name = str(item.drive_file.get("name", entry.header))
            cancelled = await self._cancel_scheduled_jobs_for_file(
                file_id,
                reason_header=f"🛑 Programación cancelada por {actor} desde /pautas",
            )
            await asyncio.to_thread(
                mark_file_state,
                file_id,
                "ALREADY_IN_GUIDELINES",
                {"name": file_name, "matched_entry": entry.header},
                self.settings.state_file_path,
            )
            if cancelled:
                await self._send_admin_message(
                    f"🛑 Programación cancelada para <b>{html.escape(entry.header)}</b> ({cancelled} job(s) detenido(s)).\n"
                    "La pauta sigue guardada como pendiente en /pautas para cuando quieras editarla o reprogramarla."
                )
            else:
                await self._send_admin_message(
                    f"ℹ️ <b>{html.escape(entry.header)}</b> ya no tenía envíos activos en cola."
                )
            return

        if action == "pauta_schedule":
            if item.drive_file is None:
                await self._send_admin_message(
                    f"⚠️ No se puede programar <b>{html.escape(entry.header)}</b> porque no se encontró su archivo en Drive."
                )
                return
            session = self._build_session_from_guideline(
                item=item,
                month_folder_id=self.cached_pautas_month_folder_id,
                guidelines_text=self.cached_pautas_guidelines_text,
            )
            self.pending_proposals[session.proposal_id] = session
            scheduled_dt = datetime.fromisoformat(session.proposal.scheduled_time)
            if scheduled_dt.tzinfo is None:
                scheduled_dt = scheduled_dt.replace(tzinfo=self._get_reference_now().tzinfo)
            now_utc = datetime.now(timezone.utc)
            run_immediately = scheduled_dt.astimezone(timezone.utc) <= now_utc
            run_date = now_utc + timedelta(seconds=1) if run_immediately else scheduled_dt
            session.status = "scheduled"

            file_id = str(item.drive_file["id"])
            file_name = str(item.drive_file.get("name", entry.header))
            await self._cancel_scheduled_jobs_for_file(
                file_id,
                exclude_proposal_id=session.proposal_id,
                reason_header=f"🔄 Programación anterior reemplazada desde /pautas por {actor}",
            )
            await asyncio.to_thread(
                mark_file_state,
                file_id,
                "APPROVED",
                {
                    "name": file_name,
                    "doc_header": entry.header,
                    "scheduled_time": scheduled_dt.isoformat(),
                },
                self.settings.state_file_path,
            )
            await self._persist_scheduled_session(session)
            await self._record_dm_learning_if_changed(
                session,
                previous_dm=session.initial_dm_message,
            )
            self.scheduler.add_job(
                self.execute_publication,
                trigger=DateTrigger(run_date=run_date),
                args=[session.proposal_id],
                id=f"publish_{session.proposal_id}",
                replace_existing=True,
                misfire_grace_time=3600,
            )
            await self._send_session_card(
                session,
                header=(
                    f"🚀 Publicando ahora por {actor} ({entry.header})"
                    if run_immediately
                    else f"✅ Programado por {actor} ({entry.header}) para {scheduled_dt.isoformat()}"
                ),
                reply_markup=None if run_immediately else self._build_scheduled_keyboard(session.proposal_id),
            )
            return

        if action == "pauta_mark_pub":
            await asyncio.to_thread(
                mark_guideline_header_published,
                entry.header,
                self.cached_pautas_month_folder_id,
                str(item.drive_file["id"]) if item.drive_file else "",
                self.settings.state_file_path,
            )
            if self.cached_pautas_month_folder_id:
                try:
                    await asyncio.to_thread(
                        mark_entry_published_in_monthly_doc,
                        self.cached_pautas_month_folder_id,
                        entry.header,
                        self.settings.google_application_credentials,
                    )
                    await asyncio.to_thread(
                        mark_guideline_snapshot_published,
                        self.cached_pautas_month_folder_id,
                        entry.header,
                        self.settings.state_file_path,
                    )
                except Exception as doc_mark_exc:
                    logger.warning(
                        "No se pudo escribir [PUBLICADO] en Google Docs para '%s': %s",
                        entry.header,
                        doc_mark_exc,
                    )
            if item.drive_file is not None:
                fid = str(item.drive_file["id"])
                fname = str(item.drive_file.get("name", entry.header))
                await asyncio.to_thread(
                    mark_file_state,
                    fid,
                    "PUBLISHED",
                    {"name": fname, "doc_header": entry.header, "manually_published": True},
                    self.settings.state_file_path,
                )
                await asyncio.to_thread(
                    mark_drive_file_published,
                    fid,
                    self.settings.google_application_credentials,
                )
            self.cached_unpublished_pautas.pop(target_id, None)
            await self._send_admin_message(
                f"☑️ Marcada por {html.escape(actor)} <b>{html.escape(entry.header)}</b> como ya publicada. "
                "Usa /pautas para ver las restantes."
            )

    def _format_trend_report_html(self, report: TrendReport) -> str:
        lines = [
            "📈 <b>Análisis de Tendencias e Ideas Virales (@nelhealthcoach)</b>",
            "",
            f"🌐 <b>Panorama actual en redes:</b>\n{html.escape(report.market_summary)}",
        ]
        if report.viral_formats_to_replicate:
            lines.append("\n🎬 <b>Formatos virales replicables para ganar seguidores:</b>")
            for idx, fmt in enumerate(report.viral_formats_to_replicate, start=1):
                lines.append(f"{idx}. {html.escape(fmt)}")

        if report.new_post_ideas:
            lines.append("\n💡 <b>Nuevas pautas sugeridas (con fuerza orgánica propia):</b>")
            for idx, idea in enumerate(report.new_post_ideas, start=1):
                cat_label = (
                    "Pro Tip (Mar/Jue/Sáb)"
                    if idea.post_category == "PRO_TIP"
                    else "Principal a cámara (Lun/Mié/Vie)"
                )
                tag_count = len(idea.hashtags.split())
                lines.append(
                    f"\n<b>{idx}. {html.escape(idea.title)}</b> — <i>{cat_label}</i>\n"
                    f"🎯 <b>Gancho (3 seg):</b> {html.escape(idea.viral_hook)}\n"
                    f"🔥 <b>Por qué tiene fuerza:</b> {html.escape(idea.why_it_trends)}\n"
                    f"🎥 <b>Guía para grabarlo/replicarlo:</b> {html.escape(idea.recording_guide)}\n"
                    f"📝 <b>Caption borrador:</b> {html.escape(idea.suggested_caption)}\n"
                    f"🏷️ <b>Hashtags ({tag_count}/{MAX_INSTAGRAM_HASHTAGS}):</b> {html.escape(idea.hashtags)}"
                )
        return "\n".join(lines)

    async def _collect_unpublished_guidelines(
        self,
        month_folder_id: str,
        guidelines_text: str,
        now: datetime | None = None,
    ) -> list[UnpublishedGuidelineItem]:
        ref_now = now or self._get_reference_now()
        month_files = await asyncio.to_thread(
            list_month_media_files,
            month_folder_id,
            self.settings.google_application_credentials,
        )
        recent_ig = await fetch_recent_instagram_media(
            ig_user_id=self.settings.ig_user_id,
            access_token=self._get_effective_meta_token(),
            limit=50,
        )
        return await asyncio.to_thread(
            find_unpublished_guidelines,
            guidelines_text,
            month_files,
            self.settings.state_file_path,
            recent_ig,
            self._active_scheduler_file_ids(),
            ref_now,
        )

    async def notify_overdue_pautas_if_needed(
        self,
        month_folder_id: str,
        guidelines_text: str,
    ) -> None:
        """Proactively notify Manuel once per day when overdue guidelines exist in `Pautas`."""
        now = self._get_reference_now()
        day_key = now.strftime("%Y-%m-%d")
        already_notified = self.notified_overdue_by_day.setdefault(day_key, set())

        try:
            unpublished = await self._collect_unpublished_guidelines(
                month_folder_id=month_folder_id,
                guidelines_text=guidelines_text,
                now=now,
            )
        except Exception as exc:
            logger.debug("No se pudo verificar pautas atrasadas en ciclo automático: %s", exc)
            return

        overdue_new = [
            item
            for item in unpublished
            if item.is_overdue
            and not item.has_active_job
            and item.entry.header not in already_notified
        ]
        if not overdue_new:
            return

        for item in overdue_new:
            already_notified.add(item.entry.header)

        lines = [
            f"⏰ <b>Detección automática: {len(overdue_new)} pauta(s) atrasada(s) sin publicar</b>",
            "",
        ]
        for item in overdue_new:
            when_str = " ".join(
                p for p in (item.entry.fecha_raw, item.entry.horario_raw) if p
            ) or "Sin fecha"
            file_label = (
                str(item.drive_file.get("name", ""))
                if item.drive_file
                else "Sin archivo en Drive"
            )
            lines.append(
                f"• <b>{html.escape(item.entry.header)}</b> — <code>{html.escape(file_label)}</code> "
                f"(<i>{html.escape(when_str)}</i>)"
            )
        lines.append("\nPulsa el botón para mover su fecha/hora, editar el caption o publicarla:")

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📋 Ver y reprogramar pautas atrasadas",
                        callback_data="pauta_refresh:list",
                    )
                ]
            ]
        )
        await self._send_long_html_message("\n".join(lines), reply_markup=keyboard)

    def _find_sessions_for_guideline(
        self,
        *,
        month_folder_id: str,
        header: str,
        short_title: str,
    ) -> list[ProposalSession]:
        """Return active `scheduled`/`pending` sessions matching a `Pautas` entry."""
        header_key = _normalize_match_text(_strip_published_marker(header))
        title_key = _normalize_match_text(short_title)
        matches: list[ProposalSession] = []
        for sess in self.pending_proposals.values():
            if sess.status not in {"scheduled", "pending"}:
                continue
            if sess.month_folder_id and month_folder_id and sess.month_folder_id != month_folder_id:
                continue
            doc_key = _normalize_match_text(_strip_published_marker(sess.doc_header))
            ex_key = _normalize_match_text(_strip_published_marker(sess.existing_doc_header))
            sess_title_key = _normalize_match_text(sess.proposal.short_title)
            if (
                (header_key and (doc_key == header_key or ex_key == header_key))
                or (title_key and sess_title_key == title_key)
            ):
                matches.append(sess)
        return matches

    def _apply_guideline_entry_to_session(
        self,
        session: ProposalSession,
        entry: GuidelineEntry,
        guidelines_text: str,
    ) -> None:
        """Apply manual Google Doc edits from `entry` onto an existing `ProposalSession`."""
        clean_header = _strip_published_marker(entry.header)
        session.guidelines_text = guidelines_text
        if clean_header:
            session.doc_header = clean_header
            session.existing_doc_header = clean_header

        is_story = (session.proposal.media_type == "STORIES") or bool(
            re.match(r"^historia\b", entry.header.strip(), re.IGNORECASE)
        )
        p = session.proposal
        p.short_title = entry.short_title or p.short_title
        p.hook_title = entry.hook_title or p.hook_title
        p.caption = entry.caption if is_story else (entry.caption or p.caption)
        if not is_story and entry.hashtags.strip():
            p.hashtags = normalize_hashtags(entry.hashtags, max_count=MAX_INSTAGRAM_HASHTAGS)
        p.promote_in_ads = entry.promote_in_ads
        p.ads_daily_budget_usd = entry.ads_daily_budget_usd if entry.promote_in_ads else 0.0
        p.ads_duration_days = entry.ads_duration_days if entry.promote_in_ads else 0
        p.ads_recommendation = entry.ads_raw or (
            "Orgánico." if not entry.promote_in_ads else "Meta Ads."
        )
        p.has_keyword_cta = entry.has_keyword_cta
        p.keyword = entry.keyword
        if entry.has_keyword_cta:
            p.target_link = entry.target_link or p.target_link or self.settings.website_url
            resolved_dm = entry.dm_message.strip()
            if resolved_dm:
                p.dm_message = ensure_dm_website_cta(resolved_dm, self.settings.website_url)
            elif entry.keyword:
                p.dm_message = _default_dm_message(
                    entry.keyword,
                    p.target_link or self.settings.website_url,
                    website_url=self.settings.website_url,
                )
        else:
            p.target_link = entry.target_link
            p.dm_message = entry.dm_message.strip()
        p.public_reply_text = entry.public_reply_text
        p.tiktok_caption = (
            ""
            if is_story
            else (entry.caption or entry.hook_title or p.short_title)
        )

    async def sync_manual_guideline_changes(
        self,
        *,
        month_folder_id: str,
        guidelines_text: str,
    ) -> list[dict[str, Any]]:
        """Detect manual edits in the monthly `Pautas` Doc, sync state/queue, and notify Telegram."""
        now = self._get_reference_now()
        entries = parse_guidelines_entries(guidelines_text, default_tz=now.tzinfo)
        prev_snapshot = await asyncio.to_thread(
            get_guideline_month_snapshot,
            month_folder_id,
            self.settings.state_file_path,
        )
        if prev_snapshot is None:
            await asyncio.to_thread(
                save_guideline_month_snapshot,
                month_folder_id,
                entries,
                self.settings.state_file_path,
            )
            return []

        current_entries_by_key: dict[str, GuidelineEntry] = {}
        current_snaps_by_key: dict[str, dict[str, Any]] = {}
        for entry in entries:
            snap = guideline_entry_snapshot(entry)
            h_key = snap["header_key"]
            current_entries_by_key[h_key] = entry
            current_snaps_by_key[h_key] = snap

        state_snapshot = await asyncio.to_thread(load_state, self.settings.state_file_path)
        recorded_files = state_snapshot.get("files", {})
        detected_events: list[dict[str, Any]] = []
        now_local_str = now.strftime("%d/%m %H:%M")

        def _find_recorded_file(header_str: str) -> tuple[str, str]:
            target_key = _normalize_match_text(_strip_published_marker(header_str))
            if not target_key:
                return "", ""
            for fid, meta in recorded_files.items():
                if not isinstance(meta, dict):
                    continue
                m_key = _normalize_match_text(_strip_published_marker(str(meta.get("matched_entry", ""))))
                d_key = _normalize_match_text(_strip_published_marker(str(meta.get("doc_header", ""))))
                if target_key in {m_key, d_key}:
                    return str(fid), str(meta.get("name", fid))
            return "", ""

        # Detect renamed entry headers (same caption, same hook+fecha+horario, or same unnumbered title)
        # so updating/resequencing a Doc title never mistakenly unschedules an active job.
        def _unnumbered_norm(hdr_text: str) -> str:
            cleaned = _strip_published_marker(hdr_text)
            cleaned = re.sub(r"^\s*(?:Pro\s*Tip\s+\d+\s*:|Historia\s+\d+\s*:)\s*", "", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r"^\s*\d{1,3}\.\s+", "", cleaned)
            return _normalize_match_text(cleaned)

        added_keys = [k for k in current_entries_by_key if k not in prev_snapshot]
        removed_keys = [k for k in prev_snapshot if k not in current_entries_by_key]
        renamed_new_to_old: dict[str, str] = {}
        used_old_keys: set[str] = set()
        for new_k in added_keys:
            new_s = current_snaps_by_key[new_k]
            new_cap = _normalize_match_text(str(new_s.get("caption", "")))
            new_hook = _normalize_match_text(str(new_s.get("hook_title", "")))
            new_unnum = _unnumbered_norm(str(new_s.get("header", "")))
            for old_k in removed_keys:
                if old_k in used_old_keys:
                    continue
                old_s = prev_snapshot[old_k]
                old_cap = _normalize_match_text(str(old_s.get("caption", "")))
                old_hook = _normalize_match_text(str(old_s.get("hook_title", "")))
                old_unnum = _unnumbered_norm(str(old_s.get("header", "")))
                same_caption = bool(new_cap and old_cap and new_cap == old_cap)
                same_story_sig = bool(
                    new_hook
                    and old_hook
                    and new_hook == old_hook
                    and str(new_s.get("fecha_raw", "")) == str(old_s.get("fecha_raw", ""))
                    and str(new_s.get("horario_raw", "")) == str(old_s.get("horario_raw", ""))
                )
                same_unnumbered = bool(new_unnum and old_unnum and new_unnum == old_unnum)
                if same_caption or same_story_sig or same_unnumbered:
                    renamed_new_to_old[new_k] = old_k
                    used_old_keys.add(old_k)
                    break

        for h_key, entry in current_entries_by_key.items():
            new_snap = current_snaps_by_key[h_key]
            renamed_from_old_key = renamed_new_to_old.get(h_key)
            old_snap = (
                prev_snapshot.get(renamed_from_old_key)
                if renamed_from_old_key is not None
                else prev_snapshot.get(h_key)
            )

            if old_snap is None:
                matched_fid, matched_fname = _find_recorded_file(entry.header)
                event = {
                    "month_folder_id": month_folder_id,
                    "header": entry.header,
                    "file_id": matched_fid,
                    "file_name": matched_fname,
                    "change_type": "added",
                    "changed_fields": [],
                    "action_taken": "Registrada en seguimiento de Pautas (usa /pautas para revisarla o programarla)",
                    "detected_at": datetime.now(timezone.utc).isoformat(),
                    "detected_at_local": now_local_str,
                }
                await asyncio.to_thread(
                    record_manual_guideline_change,
                    event,
                    self.settings.state_file_path,
                )
                detected_events.append(event)
                continue

            if old_snap.get("fingerprint") == new_snap.get("fingerprint") and renamed_from_old_key is None:
                continue

            changed_fields = diff_guideline_snapshots(old_snap, new_snap)
            if renamed_from_old_key is not None:
                changed_fields = ["Título en Doc", *changed_fields]
            if not changed_fields:
                continue

            old_header_for_match = (
                str(old_snap.get("header", ""))
                if renamed_from_old_key is not None
                else entry.header
            )
            matched_sessions = self._find_sessions_for_guideline(
                month_folder_id=month_folder_id,
                header=old_header_for_match,
                short_title=str(old_snap.get("short_title", "")) or entry.short_title,
            )
            if renamed_from_old_key is not None:
                for sess in matched_sessions:
                    sess.doc_header = entry.header
                    sess.existing_doc_header = entry.header
            matched_fid, matched_fname = _find_recorded_file(old_header_for_match)
            if not matched_fid and renamed_from_old_key is not None:
                matched_fid, matched_fname = _find_recorded_file(entry.header)
            action_notes: list[str] = []

            for sess in matched_sessions:
                s_fid = str(sess.file_metadata.get("id", "")).strip()
                s_fname = str(sess.file_metadata.get("name", s_fid))
                if s_fid and not matched_fid:
                    matched_fid, matched_fname = s_fid, s_fname

                if sess.status == "scheduled":
                    if entry.is_marked_published:
                        await self._unschedule_session(
                            sess.proposal_id,
                            actor="Edición manual en Doc Pautas",
                        )
                        await asyncio.to_thread(
                            mark_guideline_header_published,
                            entry.header,
                            month_folder_id,
                            s_fid,
                            self.settings.state_file_path,
                        )
                        if s_fid:
                            await asyncio.to_thread(
                                mark_file_state,
                                s_fid,
                                "PUBLISHED",
                                {
                                    "name": s_fname,
                                    "doc_header": entry.header,
                                    "manually_published": True,
                                    "manual_edit_at": datetime.now(timezone.utc).isoformat(),
                                },
                                self.settings.state_file_path,
                            )
                        action_notes.append(
                            "Marcada como [PUBLICADO] manualmente — envío programado cancelado"
                        )
                        continue

                    self._apply_guideline_entry_to_session(sess, entry, guidelines_text)
                    new_dt = entry.scheduled_dt
                    if new_dt is not None:
                        if new_dt.tzinfo is None:
                            new_dt = new_dt.replace(tzinfo=now.tzinfo)
                        sess.proposal.scheduled_time = new_dt.isoformat()
                        if new_dt.astimezone(timezone.utc) > datetime.now(timezone.utc):
                            await self._persist_scheduled_session(sess)
                            if s_fid:
                                await asyncio.to_thread(
                                    mark_file_state,
                                    s_fid,
                                    "APPROVED",
                                    {
                                        "name": s_fname,
                                        "doc_header": sess.doc_header or entry.header,
                                        "scheduled_time": new_dt.isoformat(),
                                        "manual_edit_at": datetime.now(timezone.utc).isoformat(),
                                    },
                                    self.settings.state_file_path,
                                )
                            self._remove_scheduler_job(f"publish_{sess.proposal_id}")
                            self.scheduler.add_job(
                                self.execute_publication,
                                trigger=DateTrigger(run_date=new_dt),
                                args=[sess.proposal_id],
                                id=f"publish_{sess.proposal_id}",
                                replace_existing=True,
                                misfire_grace_time=3600,
                            )
                            if sess.admin_messages:
                                await self._sync_proposal_cards(
                                    sess,
                                    header=(
                                        f"✏️ Editada manualmente en Doc Pautas ({entry.header}) — "
                                        f"Reprogramada para {new_dt.strftime('%d/%m %H:%M')}"
                                    ),
                                    ai_note="Cambios manuales sincronizados automáticamente desde Google Docs.",
                                    reply_markup=self._build_scheduled_keyboard(sess.proposal_id),
                                )
                            action_notes.append(
                                f"Cola actualizada y reprogramada para {new_dt.strftime('%d/%m/%Y %H:%M')}"
                            )
                        else:
                            await self._unschedule_session(
                                sess.proposal_id,
                                actor="Edición manual en Doc Pautas",
                            )
                            action_notes.append(
                                "La nueva fecha en el Doc ya pasó — programación pausada para revisión en /pautas"
                            )
                    else:
                        await self._persist_scheduled_session(sess)
                        if sess.admin_messages:
                            await self._sync_proposal_cards(
                                sess,
                                header=f"✏️ Editada manualmente en Doc Pautas ({entry.header})",
                                ai_note="Cambios manuales sincronizados automáticamente desde Google Docs.",
                                reply_markup=self._build_scheduled_keyboard(sess.proposal_id),
                            )
                        action_notes.append("Contenido programado actualizado según el Doc Pautas")

                elif sess.status == "pending":
                    self._apply_guideline_entry_to_session(sess, entry, guidelines_text)
                    if entry.scheduled_dt is not None:
                        p_dt = entry.scheduled_dt
                        if p_dt.tzinfo is None:
                            p_dt = p_dt.replace(tzinfo=now.tzinfo)
                        sess.proposal.scheduled_time = p_dt.isoformat()
                    if sess.admin_messages:
                        await self._sync_proposal_cards(
                            sess,
                            header=f"✏️ Actualizada manualmente en Doc Pautas ({entry.header})",
                            ai_note="Propuesta sincronizada con los cambios manuales del documento.",
                            reply_markup=self._build_session_keyboard(sess),
                        )
                    action_notes.append("Propuesta pendiente actualizada con los cambios del Doc")

            if not matched_sessions and matched_fid:
                prev_rec = dict(recorded_files.get(matched_fid) or {})
                prev_status = str(prev_rec.get("status", "ALREADY_IN_GUIDELINES")).upper()
                if entry.is_marked_published:
                    prev_status = "PUBLISHED"
                prev_rec["name"] = matched_fname
                prev_rec["matched_entry"] = entry.header
                prev_rec["manual_edit_at"] = datetime.now(timezone.utc).isoformat()
                await asyncio.to_thread(
                    mark_file_state,
                    matched_fid,
                    prev_status,
                    prev_rec,
                    self.settings.state_file_path,
                )
                action_notes.append(
                    "Registro en state.json actualizado (disponible en /pautas)"
                )

            if not action_notes:
                action_notes.append("Snapshot de Pautas actualizado")

            event = {
                "month_folder_id": month_folder_id,
                "header": entry.header,
                "file_id": matched_fid,
                "file_name": matched_fname,
                "change_type": "modified",
                "changed_fields": changed_fields,
                "action_taken": "; ".join(action_notes),
                "detected_at": datetime.now(timezone.utc).isoformat(),
                "detected_at_local": now_local_str,
            }
            await asyncio.to_thread(
                record_manual_guideline_change,
                event,
                self.settings.state_file_path,
            )
            detected_events.append(event)

        for h_key, old_snap in prev_snapshot.items():
            if h_key in current_entries_by_key or h_key in used_old_keys:
                continue
            old_header = str(old_snap.get("header", h_key))
            old_title = str(old_snap.get("short_title", ""))
            matched_sessions = self._find_sessions_for_guideline(
                month_folder_id=month_folder_id,
                header=old_header,
                short_title=old_title,
            )
            matched_fid, matched_fname = _find_recorded_file(old_header)
            action_taken = "Eliminada del seguimiento del Doc"
            for sess in matched_sessions:
                if sess.status == "scheduled":
                    await self._unschedule_session(
                        sess.proposal_id,
                        actor="Pauta eliminada del Doc Pautas",
                    )
                    action_taken = "Programación en cola detenida al eliminarse la pauta del Doc"
            event = {
                "month_folder_id": month_folder_id,
                "header": old_header,
                "file_id": matched_fid,
                "file_name": matched_fname,
                "change_type": "removed",
                "changed_fields": [],
                "action_taken": action_taken,
                "detected_at": datetime.now(timezone.utc).isoformat(),
                "detected_at_local": now_local_str,
            }
            await asyncio.to_thread(
                record_manual_guideline_change,
                event,
                self.settings.state_file_path,
            )
            detected_events.append(event)

        await asyncio.to_thread(
            save_guideline_month_snapshot,
            month_folder_id,
            entries,
            self.settings.state_file_path,
        )

        if detected_events:
            lines = [
                f"📝 <b>Cambios manuales detectados en el documento Pautas ({len(detected_events)})</b>",
                "",
            ]
            for ev in detected_events:
                hdr = html.escape(str(ev.get("header", "")))
                fname = str(ev.get("file_name", ""))
                file_tag = f" (<code>{html.escape(fname)}</code>)" if fname else ""
                ctype = ev.get("change_type")
                if ctype == "added":
                    lines.append(f"• ➕ <b>{hdr}</b>{file_tag} — Agregada manualmente")
                elif ctype == "removed":
                    lines.append(f"• 🗑️ <b>{hdr}</b>{file_tag} — Eliminada manualmente del Doc")
                else:
                    fields_txt = ", ".join(html.escape(str(f)) for f in (ev.get("changed_fields") or []))
                    lines.append(f"• ✏️ <b>{hdr}</b>{file_tag} — Cambios: <code>{fields_txt}</code>")
                lines.append(f"  ↳ <i>{html.escape(str(ev.get('action_taken', '')))}</i>")
            lines.append(
                "\n<i>Estos cambios quedaron registrados y se tomarán en cuenta automáticamente en las siguientes pautas.</i>"
            )
            await self._send_long_html_message("\n".join(lines))
            logger.info(
                "Sincronizados %d cambio(s) manual(es) del documento Pautas (%s).",
                len(detected_events),
                month_folder_id,
            )

        return detected_events

    async def _run_trends_analysis(
        self,
        *,
        reply_target: Any = None,
        force_refresh: bool = False,
    ) -> None:
        if reply_target is not None:
            await reply_target.reply_text(
                "🌐 Analizando tendencias actuales en Instagram Reels, TikTok y Shorts para sugerir nuevas ideas..."
            )
        now = self._get_reference_now()
        year_str = now.strftime("%Y")
        month_str = now.strftime("%m")
        creds = self.settings.google_application_credentials

        guidelines_text = ""
        try:
            resolution = await asyncio.to_thread(
                ensure_current_month_folder,
                self.settings.drive_root_folder_id,
                year_str,
                month_str,
                creds,
                False,
            )
            if resolution.folder_id:
                guidelines_text = await asyncio.to_thread(
                    get_monthly_guidelines,
                    resolution.folder_id,
                    creds,
                )
        except Exception as exc:
            logger.debug("Sin pautas previas para contexto de tendencias (%s/%s): %s", year_str, month_str, exc)

        perf_memory = ""
        try:
            mem_data = await asyncio.to_thread(get_performance_memory, self.settings.state_file_path)
            perf_memory = str(mem_data.get("winning_insights", "")).strip()
        except Exception:
            perf_memory = ""

        try:
            report = await asyncio.to_thread(
                generate_trend_ideas,
                guidelines_text,
                now,
                self.settings.gemini_api_key,
                self.settings.gemini_model,
                force_refresh,
                perf_memory,
            )
            self.cached_trend_ideas = list(report.new_post_ideas)
            report_html = self._format_trend_report_html(report)

            kb_rows: list[list[InlineKeyboardButton]] = []
            script_row: list[InlineKeyboardButton] = []
            for idx, idea in enumerate(self.cached_trend_ideas):
                script_row.append(
                    InlineKeyboardButton(
                        f"📝 Guion {idx + 1}",
                        callback_data=f"script_idea:{idx}",
                    )
                )
                if len(script_row) == 3:
                    kb_rows.append(script_row)
                    script_row = []
            if script_row:
                kb_rows.append(script_row)

            kb_rows.append(
                [
                    InlineKeyboardButton(
                        "🔄 Actualizar sugerencias y tendencias",
                        callback_data="trends:refresh",
                    )
                ]
            )
            await self._send_long_html_message(
                report_html,
                reply_markup=InlineKeyboardMarkup(kb_rows),
            )
        except Exception as exc:
            logger.exception("Error generando reporte de tendencias: %s", exc)
            await self.notify_error(f"Error analizando tendencias de redes sociales: {exc}")

    async def _generate_and_send_script(self, topic_or_idea: str) -> None:
        now = self._get_reference_now()
        year_str = now.strftime("%Y")
        month_str = now.strftime("%m")
        creds = self.settings.google_application_credentials

        resolution = await asyncio.to_thread(
            ensure_current_month_folder,
            self.settings.drive_root_folder_id,
            year_str,
            month_str,
            creds,
            True,
        )
        month_folder_id = resolution.folder_id
        guidelines_text = ""
        if month_folder_id:
            try:
                guidelines_text = await asyncio.to_thread(
                    get_monthly_guidelines,
                    month_folder_id,
                    creds,
                )
            except Exception:
                guidelines_text = ""

        mem_data = await asyncio.to_thread(get_performance_memory, self.settings.state_file_path)
        perf_memory = str(mem_data.get("winning_insights", "")).strip()

        script: VideoScriptResult = await asyncio.to_thread(
            generate_video_script,
            topic_or_idea,
            guidelines_text,
            self.settings.gemini_api_key,
            self.settings.gemini_model,
            perf_memory,
        )

        doc_url = ""
        drive_warning = ""
        if month_folder_id:
            cat_str = "Pro Tip (Mar/Jue/Sáb)" if script.format_type == "PRO_TIP" else "Principal a cámara (Lun/Mié/Vie)"
            script_lines = [
                f"GUION: {script.title}",
                f"Fecha: {now.strftime('%d/%m/%Y')}",
                f"Formato: {cat_str}",
                f"Gancho (0-3s): {script.hook_0_3s}",
                f"Desarrollo (3-45s): {script.body_3_45s}",
                f"Cierre y CTA (45-60s): {script.cta_45_60s}",
                f"Notas de grabación: {script.recording_notes}",
                f"Caption: {script.caption}",
                f"Hashtags: {script.hashtags}",
            ]
            try:
                doc_id, _ = await asyncio.to_thread(
                    append_or_create_scripts_doc,
                    month_folder_id,
                    script_lines,
                    "Guiones",
                    creds,
                )
                doc_url = f"https://docs.google.com/document/d/{doc_id}/edit"
            except DriveServiceError as drive_exc:
                logger.warning("No se pudo guardar guion en Google Docs: %s", drive_exc)
                drive_warning = str(drive_exc)

        tag_count = len(script.hashtags.split())
        msg_lines = [
            f"🎬 <b>Guion listo para grabar: {html.escape(script.title)}</b>",
            f"🏷️ <b>Formato:</b> {'Pro Tip' if script.format_type == 'PRO_TIP' else 'Principal a cámara'}",
            "",
            f"🎯 <b>Gancho (0-3s):</b>\n{html.escape(script.hook_0_3s)}",
            f"🗣️ <b>Desarrollo (3-45s):</b>\n{html.escape(script.body_3_45s)}",
            f"📣 <b>Cierre y CTA (45-60s):</b>\n{html.escape(script.cta_45_60s)}",
            f"🎥 <b>Notas de grabación:</b>\n<i>{html.escape(script.recording_notes)}</i>",
            "",
            f"📝 <b>Caption sugerido:</b>\n{html.escape(script.caption)}",
            f"🏷️ <b>Hashtags ({tag_count}/{MAX_INSTAGRAM_HASHTAGS}):</b>\n{html.escape(script.hashtags)}",
        ]
        if doc_url:
            msg_lines.append(f"\n📄 <a href=\"{doc_url}\">Abrir documento Guiones en Drive ({year_str}/{month_str})</a>")
        elif drive_warning:
            msg_lines.append(
                f"\n⚠️ <b>No se pudo guardar automáticamente en Google Docs 'Guiones':</b>\n"
                f"<i>{html.escape(drive_warning)}</i>"
            )
        await self._send_long_html_message("\n".join(msg_lines))

    async def _handle_script_from_idea(self, reply_target: Any, idx_str: str) -> None:
        try:
            idx = int(idx_str)
            idea = self.cached_trend_ideas[idx]
        except (ValueError, IndexError):
            await self._send_admin_message(
                "⚠️ Esa sugerencia ya expiró. Usa /sugerencias para generar nuevas o /guion <tema>."
            )
            return

        if reply_target is not None:
            await reply_target.reply_text(
                f"📝 Redactando guion listo para grabar sobre: {idea.title}..."
            )
        topic = (
            f"Título: {idea.title}\n"
            f"Categoría: {idea.post_category}\n"
            f"Gancho: {idea.viral_hook}\n"
            f"Guía: {idea.recording_guide}\n"
            f"Enfoque: {idea.why_it_trends}"
        )
        try:
            await self._generate_and_send_script(topic)
        except Exception as exc:
            logger.exception("Error generando guion desde idea %s: %s", idx_str, exc)
            await self.notify_error(f"Error generando guion: {exc}")

    async def generate_and_save_weekly_report(
        self,
        *,
        reference_dt: datetime | None = None,
    ) -> None:
        """Collect IG + Meta Ads + TikTok weekly metrics, save Google Doc in Estadísticas/Semana X, and notify."""
        now = reference_dt or self._get_reference_now()
        year_str = now.strftime("%Y")
        month_str = now.strftime("%m")
        creds = self.settings.google_application_credentials

        week_num, week_start, week_end = compute_month_week_info(now)
        is_month_end = is_last_weekly_report_of_month(now)
        spanish_months = (
            "",
            "enero",
            "febrero",
            "marzo",
            "abril",
            "mayo",
            "junio",
            "julio",
            "agosto",
            "septiembre",
            "octubre",
            "noviembre",
            "diciembre",
        )
        month_label = f"{spanish_months[now.month]} {now.year}"
        period_short = f"del {week_start.strftime('%d/%m')} al {week_end.strftime('%d/%m')}"
        report_title = f"Informe Semanal de métricas semana {week_num} ({period_short})"

        # Ensure at least the previous 7 days are covered in metrics (helpful on Week 1 of a new month)
        rolling_7d_start = (now - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
        metrics_since_dt = min(week_start, rolling_7d_start)
        metrics_until_dt = max(week_end, now)

        resolution = await asyncio.to_thread(
            ensure_current_month_folder,
            self.settings.drive_root_folder_id,
            year_str,
            month_str,
            creds,
            True,
        )
        if not resolution.folder_id:
            raise RuntimeError(f"No se pudo resolver la carpeta {year_str}/{month_str} en Drive.")
        month_folder_id = resolution.folder_id

        _, week_folder_id, _ = await asyncio.to_thread(
            ensure_statistics_week_folder,
            month_folder_id,
            week_num,
            creds,
        )

        previous_reports = await asyncio.to_thread(
            collect_previous_weekly_reports,
            self.settings.drive_root_folder_id,
            month_folder_id,
            year_str,
            month_str,
            week_num,
            creds,
        )

        guidelines_text = ""
        try:
            guidelines_text = await asyncio.to_thread(
                get_monthly_guidelines,
                month_folder_id,
                creds,
            )
        except Exception:
            guidelines_text = ""

        meta_token = self._get_effective_meta_token()
        ig_metrics = await fetch_instagram_weekly_metrics(
            ig_user_id=self.settings.ig_user_id,
            access_token=meta_token,
            since_dt=metrics_since_dt.astimezone(timezone.utc),
            until_dt=metrics_until_dt.astimezone(timezone.utc),
            limit=50,
        )
        meta_ads_metrics = await fetch_meta_ads_weekly_insights(
            access_token=meta_token,
            ad_account_id=self.settings.meta_ad_account_id,
            since_date=metrics_since_dt.strftime("%Y-%m-%d"),
            until_date=metrics_until_dt.strftime("%Y-%m-%d"),
        )
        tiktok_videos = await fetch_tiktok_recent_videos(
            client_key=self.settings.tiktok_client_key,
            client_secret=self.settings.tiktok_client_secret,
            refresh_token=self.settings.tiktok_refresh_token,
            access_token=self.settings.tiktok_access_token,
            state_path=self.settings.state_file_path,
        )
        week_key = format_tiktok_week_key(now)
        tiktok_snapshot = await asyncio.to_thread(
            get_tiktok_weekly_snapshots,
            week_key,
            self.settings.state_file_path,
        )
        tiktok_captures = [
            c for c in (tiktok_snapshot.get("captures") or []) if isinstance(c, dict)
        ]

        report = await asyncio.to_thread(
            generate_weekly_metrics_report,
            report_title,
            f"{metrics_since_dt.strftime('%d/%m/%Y')} - {metrics_until_dt.strftime('%d/%m/%Y')} (semana {week_num}: {period_short})",
            ig_metrics,
            meta_ads_metrics,
            tiktok_videos,
            guidelines_text,
            self.settings.gemini_api_key,
            self.settings.gemini_model,
            previous_reports,
            is_month_end,
            month_label,
            week_num == 1,
            tiktok_captures,
        )

        await asyncio.to_thread(
            save_performance_memory,
            {
                "last_updated": now.isoformat(),
                "last_week_label": f"{year_str}/{month_str} - Semana {week_num}",
                "winning_insights": report.winning_insights,
            },
            self.settings.state_file_path,
        )

        folder_url = f"https://drive.google.com/drive/folders/{week_folder_id}"
        captures_note = (
            f"\n📸 <b>Captures de TikTok incluidos:</b> {len(tiktok_captures)}"
            if tiktok_captures
            else ""
        )
        extra_note = (
            f"\n📅 <i>Incluye Resumen Mensual Consolidado de {month_label}.</i>"
            if is_month_end
            else ""
        ) + captures_note

        try:
            doc_id, created = await asyncio.to_thread(
                create_or_update_google_doc,
                week_folder_id,
                report_title,
                report.report_document_text,
                (
                    "Resumen",
                    "RESUMEN MENSUAL",
                    "Análisis",
                    "Cuenta:",
                    "Publicaciones:",
                    "Meta Ads:",
                    "TikTok:",
                    "Ganadores:",
                    "Recomendaciones:",
                ),
                creds,
            )
        except DriveServiceError as drive_exc:
            logger.warning(
                "Informe semanal generado pero no pudo crearse en Google Docs (%s): %s",
                week_folder_id,
                drive_exc,
            )
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", report_title).strip("_") or "informe_semanal"
            doc_sent = await self._broadcast_admin_document(
                document_bytes=report.report_document_text.encode("utf-8"),
                filename=f"{safe_name}.txt",
                caption=f"📊 <b>{html.escape(report_title)}</b> (respaldo local por error de Drive)",
            )
            quota_note = (
                "La Service Account de Google Drive no tiene cuota para crear archivos nuevos en carpetas personales."
                if isinstance(drive_exc, DriveStorageQuotaError)
                else str(drive_exc)
            )
            msg_parts = [
                f"📊 <b>Informe Semanal de Métricas generado (sin guardar en Google Docs)</b>",
                f"📄 <b>Título:</b> <code>{html.escape(report_title)}</code>",
                f"📁 <b>Carpeta destino:</b> <code>{year_str}/{month_str}/Estadísticas/Semana {week_num}</code>{extra_note}",
                f"⚠️ <b>Motivo en Drive:</b> {html.escape(quota_note)}",
                f"📝 <b>Resumen ejecutivo:</b>\n{html.escape(report.executive_summary)}",
                f"📂 <a href=\"{folder_url}\">Abrir carpeta Semana {week_num}</a>",
                f"ℹ️ <i>{html.escape(str(drive_exc))}</i>",
            ]
            if not doc_sent:
                msg_parts.append("📄 <b>Informe completo:</b>")
                raw_text = report.report_document_text.strip()
                step = 3200
                for start in range(0, len(raw_text), step):
                    chunk_plain = raw_text[start : start + step]
                    msg_parts.append(f"<pre>{html.escape(chunk_plain)}</pre>")
            await self._send_long_html_message("\n\n".join(msg_parts))
            return

        doc_url = f"https://docs.google.com/document/d/{doc_id}/edit"
        verb = "creado" if created else "actualizado"
        await self._send_admin_message(
            f"📊 <b>Informe Semanal de Métricas {verb}</b>\n\n"
            f"📄 <b>Documento:</b> <code>{html.escape(report_title)}</code>\n"
            f"📁 <b>Ubicación:</b> <code>{year_str}/{month_str}/Estadísticas/Semana {week_num}</code>"
            f"{extra_note}\n\n"
            f"🔗 <a href=\"{doc_url}\">Abrir informe en Google Docs</a>\n"
            f"📂 <a href=\"{folder_url}\">Abrir carpeta Semana {week_num}</a>"
        )

    async def cmd_start(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return
        await update.effective_message.reply_text(
            "🤖 <b>Agente @nelhealthcoach activo</b>\n\n"
            f"Reviso <code>Publicaciones</code> en Google Drive cada <b>{self.poll_interval_minutes} min</b> "
            f"y atiendo comentarios/DMs desde el webhook (puerto <b>{self.settings.webhook_port}</b>).\n\n"
            "📌 <b>Control diario y agenda</b>\n"
            "• /resumen — Qué tienes pendiente hoy con paso a paso y botones\n"
            "• /status — <b>Cola automática del bot</b>: solo lo que se va a publicar solo y cuándo (si no aparece aquí, NO está programado)\n"
            "• /calendario — <b>Mapa de 14 días</b>: muestra qué días ya tienen envío en cola (🕒), cuáles están solo en el Doc sin programar (⚠️) y huecos libres (⬜)\n\n"
            "✏️ <b>Pautas y videos</b>\n"
            "• /pautas — <b>Ver/editar el Doc Pautas</b>: lista pautas sin publicar (y botón <i>Ver todas</i> para ver las publicadas, reabrir o programar)\n"
            "• /check — <b>Buscar videos NUEVOS en Drive</b>: escanea <code>Publicaciones</code> por archivos que aún NO tienen pauta en el Doc\n"
            "• /republicar — <b>Rescatar atrasadas o borradas de IG</b> para reabrirlas y volver a programar\n"
            "• /cancelar — Quitar publicaciones de la cola o descartar propuestas\n"
            "• <b>Enviar video (≤20 MB) por chat</b> — Con caption opcional (se conserva tal cual) para armar la pauta y subirlo directo a <code>Publicaciones</code>\n\n"
            "💬 <b>Interacción y creación</b>\n"
            "• /mensajes (o /dms) — Consultar DMs y solicitudes de mensajes en IG\n"
            "• /recursos — Escanear y listar archivos en <code>Guías PDF y recursos</code>\n"
            "• /sugerencias (o /suggest) — Analizar tendencias y sugerir ideas virales\n"
            "• /guion [tema] — Generar guion hablado listo para grabar y guardarlo en Drive\n\n"
            "📊 <b>Métricas y sistema</b>\n"
            "• /metricas [anterior | semana N | fecha] — Generar informe semanal en Google Docs\n"
            "• /captures — Ver captures de estadísticas de TikTok guardados\n"
            "• /token — Verificar vigencia y renovar <code>META_ACCESS_TOKEN</code>\n"
            "• /id — Ver tu Chat ID personal",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_check(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return
        await update.effective_message.reply_text("🔍 Escaneando carpeta del mes actual en Drive...")
        if self.scan_callback is not None:
            try:
                await self.scan_callback(manual=True)
            except TypeError:
                await self.scan_callback()
        else:
            logger.warning("cmd_check invocado sin scan_callback configurado.")

    async def cmd_recursos(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return
        await update.effective_message.reply_text(
            f"📚 Escaneando carpeta <code>{html.escape(self.settings.drive_resources_folder_name)}</code> en Drive...",
            parse_mode=ParseMode.HTML,
        )
        try:
            res = await self.sync_and_notify_resources()
            catalog = await asyncio.to_thread(get_resources_catalog, self.settings.state_file_path)
            folder_url = (
                f"https://drive.google.com/drive/folders/{res.folder_id}"
                if res.folder_id
                else ""
            )
            if not catalog:
                link_line = (
                    f"\n\n🔗 <a href=\"{folder_url}\">Abrir {html.escape(res.folder_name)} en Google Drive</a>"
                    if folder_url
                    else ""
                )
                await update.effective_message.reply_text(
                    f"📂 La carpeta <b>{html.escape(res.folder_name)}</b> está conectada, pero aún no tiene archivos.{link_line}",
                    parse_mode=ParseMode.HTML,
                )
                return

            lines = [
                f"📚 <b>{html.escape(res.folder_name)}</b> ({len(catalog)} archivo(s) disponible(s)):\n"
            ]
            for idx, item in enumerate(catalog[:15], start=1):
                name = html.escape(str(item.get("name", "Recurso")))
                url = html.escape(str(item.get("url", "")))
                summary = html.escape(str(item.get("summary", "")))
                entry_line = f"{idx}. <code>{name}</code>"
                if url:
                    entry_line += f"\n   🔗 {url}"
                if summary:
                    entry_line += f"\n   📝 <i>{summary}</i>"
                lines.append(entry_line)
            if folder_url:
                lines.append(f"\n📂 <a href=\"{folder_url}\">Abrir carpeta en Google Drive</a>")
            await self._send_long_html_message("\n".join(lines))
        except Exception as exc:
            logger.exception("Error ejecutando /recursos: %s", exc)
            await self.notify_error(f"Error consultando Guías PDF y recursos: {exc}")

    async def _collect_daily_summary_snapshot(self) -> dict[str, Any]:
        """Gather actionable pending items (overdue/unscheduled Pautas, proposals, IG replies, tokens)."""
        now = self._get_reference_now()
        today = now.date()
        year_str = now.strftime("%Y")
        month_str = now.strftime("%m")
        creds = self.settings.google_application_credentials

        pending_proposals = [
            s for s in self.pending_proposals.values() if s.status == "pending"
        ]

        pending_ig: list[IgInteractionSession] = []
        for sess in self.pending_ig_interactions.values():
            if sess.status != "pending":
                continue
            already_done = await asyncio.to_thread(
                is_comment_processed,
                sess.event_id,
                self.settings.state_file_path,
            )
            if already_done:
                sess.status = "ignored"
                continue
            pending_ig.append(sess)

        overdue_pautas: list[UnpublishedGuidelineItem] = []
        unscheduled_pautas: list[UnpublishedGuidelineItem] = []
        today_scheduled: list[str] = []
        seen_today_labels: set[str] = set()

        def _add_today_label(label: str, dt_val: datetime) -> None:
            clean = label.strip()
            key = f"{clean.lower()}|{dt_val.strftime('%H:%M')}"
            if clean and key not in seen_today_labels:
                seen_today_labels.add(key)
                today_scheduled.append(f"{dt_val.strftime('%H:%M')} — {clean}")

        try:
            resolution = await asyncio.to_thread(
                ensure_current_month_folder,
                self.settings.drive_root_folder_id,
                year_str,
                month_str,
                creds,
                False,
            )
            if resolution.folder_id:
                month_folder_id = resolution.folder_id
                guidelines_text = await asyncio.to_thread(
                    get_monthly_guidelines,
                    month_folder_id,
                    creds,
                )
                month_files = await asyncio.to_thread(
                    list_month_media_files,
                    month_folder_id,
                    creds,
                )
                recent_ig: list[dict[str, Any]] = []
                try:
                    recent_ig = await fetch_recent_instagram_media(
                        ig_user_id=self.settings.ig_user_id,
                        access_token=self._get_effective_meta_token(),
                        limit=50,
                    )
                except Exception as ig_exc:
                    logger.debug("Resumen diario omitió cruce con IG por error transitorio: %s", ig_exc)

                unpublished = await asyncio.to_thread(
                    find_unpublished_guidelines,
                    guidelines_text,
                    month_files,
                    self.settings.state_file_path,
                    recent_ig,
                    self._active_scheduler_file_ids(),
                    now,
                )
                for item in unpublished:
                    if item.has_active_job:
                        if item.entry.scheduled_dt is not None:
                            local_dt = (
                                item.entry.scheduled_dt.astimezone(now.tzinfo)
                                if item.entry.scheduled_dt.tzinfo
                                else item.entry.scheduled_dt.replace(tzinfo=now.tzinfo)
                            )
                            if local_dt.date() == today:
                                _add_today_label(item.entry.header, local_dt)
                    elif item.is_overdue:
                        overdue_pautas.append(item)
                    else:
                        unscheduled_pautas.append(item)
        except Exception as exc:
            logger.warning("No se pudo consultar Pautas/Drive en resumen diario: %s", exc)

        jobs = self.scheduler.get_jobs() if self.scheduler is not None else []
        for job in jobs:
            if not job.id.startswith("publish_") or job.next_run_time is None:
                continue
            local_run = job.next_run_time.astimezone(now.tzinfo)
            if local_run.date() != today:
                continue
            pid = job.id.removeprefix("publish_")
            sess = self.pending_proposals.get(pid)
            label = (
                (sess.doc_header or sess.existing_doc_header or str(sess.file_metadata.get("name", pid)))
                if sess is not None
                else pid
            )
            _add_today_label(label, local_run)

        token_alerts: list[str] = []
        if self.last_meta_token_status is not None:
            st = self.last_meta_token_status
            if not st.is_valid:
                token_alerts.append("Meta Access Token inválido o vencido → usa /token")
            elif not st.is_permanent and st.days_remaining is not None and st.days_remaining <= 7:
                token_alerts.append(f"Meta Token vence en {st.days_remaining} día(s) → usa /token")
        if self.last_google_oauth_status is not None:
            gst = self.last_google_oauth_status
            if gst.enabled and (not gst.is_valid or gst.needs_renewal):
                token_alerts.append("Token OAuth de Google Drive por renovar (revisa /token o consola)")

        has_editorial_pending = bool(
            overdue_pautas
            or unscheduled_pautas
            or pending_proposals
            or pending_ig
        )
        has_pending = bool(has_editorial_pending or token_alerts)
        return {
            "now": now,
            "overdue_pautas": overdue_pautas,
            "unscheduled_pautas": unscheduled_pautas,
            "pending_proposals": pending_proposals,
            "pending_ig": pending_ig,
            "today_scheduled": today_scheduled,
            "token_alerts": token_alerts,
            "has_editorial_pending": has_editorial_pending,
            "has_pending": has_pending,
        }

    def _format_daily_summary_html_and_markup(
        self,
        snapshot: dict[str, Any],
        *,
        slot_label: str = "",
        include_token_alerts: bool = True,
    ) -> tuple[str, InlineKeyboardMarkup]:
        now: datetime = snapshot["now"]
        overdue_pautas: list[UnpublishedGuidelineItem] = snapshot["overdue_pautas"]
        unscheduled_pautas: list[UnpublishedGuidelineItem] = snapshot["unscheduled_pautas"]
        pending_proposals: list[ProposalSession] = snapshot["pending_proposals"]
        pending_ig: list[IgInteractionSession] = snapshot["pending_ig"]
        today_scheduled: list[str] = snapshot["today_scheduled"]
        token_alerts: list[str] = snapshot["token_alerts"] if include_token_alerts else []
        has_pending = bool(
            overdue_pautas
            or unscheduled_pautas
            or pending_proposals
            or pending_ig
            or token_alerts
        )

        title_label = slot_label.strip() or f"Resumen de pendientes ({now.strftime('%H:%M')})"
        if not has_pending:
            lines = [
                f"📋 <b>{html.escape(title_label)}</b>",
                "",
                "✅ <b>Todo al día, no hay pendientes por resolver.</b>",
            ]
            if today_scheduled:
                lines.append(
                    "📅 <b>En cola para hoy:</b> "
                    + ", ".join(f"<code>{html.escape(x)}</code>" for x in today_scheduled[:4])
                )
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔄 Actualizar resumen", callback_data="summary_open:refresh")]]
            )
            return "\n".join(lines), kb

        lines = [f"📋 <b>{html.escape(title_label)}</b>"]
        if today_scheduled:
            lines.append(
                "📅 <b>En cola hoy:</b> "
                + ", ".join(f"<code>{html.escape(x)}</code>" for x in today_scheduled[:3])
            )

        if overdue_pautas:
            lines.append(f"\n⏰ <b>Pautas atrasadas ({len(overdue_pautas)}):</b>")
            for item in overdue_pautas[:4]:
                when = " ".join(p for p in (item.entry.fecha_raw, item.entry.horario_raw) if p) or "Sin fecha"
                lines.append(
                    f"• <code>{html.escape(item.entry.header)}</code> (<i>{html.escape(when)}</i>)"
                )
            if len(overdue_pautas) > 4:
                lines.append(f"• <i>… y {len(overdue_pautas) - 4} más</i>")
            lines.append(
                "👉 <i>Paso a paso:</i> pulsa <b>📋 Ver /pautas</b> → elige la pauta → cambia fecha o pulsa <b>Publicar ahora</b>."
            )

        if unscheduled_pautas:
            lines.append(f"\n🗓️ <b>Pautas del Doc sin programar en cola ({len(unscheduled_pautas)}):</b>")
            for item in unscheduled_pautas[:4]:
                when = " ".join(p for p in (item.entry.fecha_raw, item.entry.horario_raw) if p) or "Sin fecha"
                lines.append(
                    f"• <code>{html.escape(item.entry.header)}</code> (<i>{html.escape(when)}</i>)"
                )
            if len(unscheduled_pautas) > 4:
                lines.append(f"• <i>… y {len(unscheduled_pautas) - 4} más</i>")
            lines.append(
                "👉 <i>Paso a paso:</i> pulsa <b>📋 Ver /pautas</b> → abre la pauta → pulsa <b>Programar en su fecha</b>."
            )

        if pending_proposals:
            lines.append(f"\n📝 <b>Propuestas nuevas esperando aprobación ({len(pending_proposals)}):</b>")
            names = [
                f"<code>{html.escape(str(s.file_metadata.get('name', s.proposal_id)))}</code>"
                for s in pending_proposals[:4]
            ]
            extra = f" <i>(+{len(pending_proposals) - 4} más)</i>" if len(pending_proposals) > 4 else ""
            lines.append("• " + ", ".join(names) + extra)
            lines.append(
                "👉 <i>Paso a paso:</i> pulsa <b>📝 Ver propuestas</b> → revisa la tarjeta y pulsa <b>Aprobar</b> o <b>Pedir Cambio</b>."
            )

        if pending_ig:
            lines.append(f"\n💬 <b>Comentarios / DMs IG sin responder ({len(pending_ig)}):</b>")
            for ig_sess in pending_ig[:4]:
                kind = "DM" if ig_sess.interaction_type == "DM" else "Comentario"
                snippet = ig_sess.message_text.replace("\n", " ").strip()
                if len(snippet) > 48:
                    snippet = snippet[:45].rstrip() + "..."
                lines.append(
                    f"• <code>{html.escape(ig_sess.sender_label)}</code> ({kind}): <i>\"{html.escape(snippet)}\"</i>"
                )
            if len(pending_ig) > 4:
                lines.append(f"• <i>… y {len(pending_ig) - 4} más</i>")
            lines.append(
                "👉 <i>Paso a paso:</i> pulsa <b>💬 Ver mensajes IG</b> → elige una respuesta sugerida o escribe una propia."
            )

        if token_alerts:
            lines.append("\n🔑 <b>Alertas técnicas:</b>")
            for alert in token_alerts:
                lines.append(f"• {html.escape(alert)}")

        button_rows: list[list[InlineKeyboardButton]] = []
        if overdue_pautas or unscheduled_pautas:
            button_rows.append(
                [InlineKeyboardButton("📋 Ver /pautas", callback_data="summary_open:pautas")]
            )
        if pending_proposals:
            button_rows.append(
                [InlineKeyboardButton("📝 Ver propuestas pendientes", callback_data="summary_open:proposals")]
            )
        if pending_ig:
            button_rows.append(
                [InlineKeyboardButton("💬 Ver mensajes IG", callback_data="summary_open:ig")]
            )
        button_rows.append(
            [InlineKeyboardButton("🔄 Actualizar resumen", callback_data="summary_open:refresh")]
        )
        return "\n".join(lines), InlineKeyboardMarkup(button_rows)

    async def send_daily_summary(
        self,
        *,
        slot_label: str = "",
        notify_when_empty: bool = False,
        reply_target: Any | None = None,
        reply_chat_id: int | None = None,
    ) -> bool:
        """Build and send the compact actionable summary; stay silent when empty unless requested."""
        snapshot = await self._collect_daily_summary_snapshot()
        tech_ids = set(await self._resolve_tech_admin_chat_ids())

        if reply_target is not None:
            resolved_chat_id = reply_chat_id
            if not isinstance(resolved_chat_id, int):
                candidate = getattr(reply_target, "chat_id", None)
                if isinstance(candidate, int):
                    resolved_chat_id = candidate
                else:
                    chat_obj = getattr(reply_target, "chat", None)
                    chat_obj_id = getattr(chat_obj, "id", None)
                    if isinstance(chat_obj_id, int):
                        resolved_chat_id = chat_obj_id
            include_tech = bool(isinstance(resolved_chat_id, int) and resolved_chat_id in tech_ids)
            chat_has_pending = bool(
                snapshot["has_editorial_pending"] or (include_tech and snapshot["token_alerts"])
            )
            if not chat_has_pending and not notify_when_empty:
                logger.debug("Resumen '%s': sin pendientes; no se envía notificación.", slot_label)
                return False
            text, markup = self._format_daily_summary_html_and_markup(
                snapshot,
                slot_label=slot_label,
                include_token_alerts=include_tech,
            )
            await reply_target.reply_text(
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return True

        if self.application is None:
            raise RuntimeError("Telegram Application no inicializada.")

        sent_any = False
        for chat_id in self.settings.telegram_admin_chat_ids:
            is_tech = chat_id in tech_ids
            chat_has_pending = bool(
                snapshot["has_editorial_pending"] or (is_tech and snapshot["token_alerts"])
            )
            if not chat_has_pending and not notify_when_empty:
                continue
            text, markup = self._format_daily_summary_html_and_markup(
                snapshot,
                slot_label=slot_label,
                include_token_alerts=is_tech,
            )
            try:
                await self.application.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=markup,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                sent_any = True
            except Exception as exc:
                logger.warning("No se pudo enviar resumen diario a chat_id=%s: %s", chat_id, exc)
        if not sent_any:
            logger.debug("Resumen '%s': sin pendientes; no se envía notificación.", slot_label)
        return sent_any

    async def _handle_summary_callback(
        self,
        update: Update,
        query: Any,
        target: str,
    ) -> None:
        if target == "pautas":
            await self._render_pautas_list_and_send()
            return

        if target == "proposals":
            pending = [s for s in self.pending_proposals.values() if s.status == "pending"]
            if not pending:
                await query.message.reply_text("ℹ️ Ya no hay propuestas nuevas esperando aprobación.")
                return
            for sess in pending[:5]:
                await self._send_session_card(
                    sess,
                    header="📸 Propuesta pendiente de aprobación",
                    reply_markup=self._build_session_keyboard(sess),
                )
            if len(pending) > 5:
                await query.message.reply_text(
                    f"ℹ️ Mostrando 5 de {len(pending)} propuestas pendientes. Aprueba o descarta estas para continuar."
                )
            return

        if target == "ig":
            active_ig: list[IgInteractionSession] = []
            for sess in self.pending_ig_interactions.values():
                if sess.status != "pending":
                    continue
                if await asyncio.to_thread(
                    is_comment_processed,
                    sess.event_id,
                    self.settings.state_file_path,
                ):
                    sess.status = "ignored"
                    continue
                active_ig.append(sess)
            if not active_ig:
                await query.message.reply_text(
                    "ℹ️ No hay comentarios ni DMs pendientes en memoria. Usa /mensajes para consultar Instagram en vivo."
                )
                return
            for ig_sess in active_ig[:5]:
                sent_map = await self._broadcast_admin_message(
                    self._format_ig_interaction_html(ig_sess),
                    reply_markup=self._build_ig_interaction_keyboard(ig_sess),
                )
                ig_sess.admin_messages = sent_map
            if len(active_ig) > 5:
                await query.message.reply_text(
                    f"ℹ️ Mostrando 5 de {len(active_ig)} mensajes pendientes."
                )
            return

        if target == "refresh":
            eff_chat = getattr(update, "effective_chat", None)
            eff_chat_id = getattr(eff_chat, "id", None)
            await self.send_daily_summary(
                slot_label="Resumen actualizado",
                notify_when_empty=True,
                reply_target=query.message,
                reply_chat_id=eff_chat_id if isinstance(eff_chat_id, int) else None,
            )

    async def cmd_resumen(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return
        await update.effective_message.reply_text("📋 Preparando resumen de pendientes...")
        try:
            eff_chat = getattr(update, "effective_chat", None)
            eff_chat_id = getattr(eff_chat, "id", None)
            await self.send_daily_summary(
                slot_label="Resumen de pendientes",
                notify_when_empty=True,
                reply_target=update.effective_message,
                reply_chat_id=eff_chat_id if isinstance(eff_chat_id, int) else None,
            )
        except Exception as exc:
            logger.exception("Error ejecutando /resumen: %s", exc)
            await self.notify_error(f"Error generando el resumen de pendientes: {exc}")

    async def cmd_pautas(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return
        await update.effective_message.reply_text(
            "📋 Revisando el documento de Pautas, Drive e Instagram para listar pautas sin publicar..."
        )
        try:
            await self._render_pautas_list_and_send()
        except Exception as exc:
            logger.exception("Error ejecutando /pautas: %s", exc)
            await self.notify_error(f"Error al listar pautas sin publicar: {exc}")

    async def cmd_tendencias(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return
        await self._run_trends_analysis(
            reply_target=update.effective_message,
            force_refresh=True,
        )

    async def cmd_calendario(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return

        now = self._get_reference_now()
        year_str = now.strftime("%Y")
        month_str = now.strftime("%m")
        creds = self.settings.google_application_credentials

        try:
            resolution = await asyncio.to_thread(
                ensure_current_month_folder,
                self.settings.drive_root_folder_id,
                year_str,
                month_str,
                creds,
                False,
            )
            guidelines_text = ""
            if resolution.folder_id:
                guidelines_text = await asyncio.to_thread(
                    get_monthly_guidelines,
                    resolution.folder_id,
                    creds,
                )
        except Exception as exc:
            await self.notify_error(f"No se pudo leer Pautas para el calendario: {exc}")
            return

        entries = parse_guidelines_entries(guidelines_text, default_tz=now.tzinfo)
        active_sessions = [
            s for s in self.pending_proposals.values() if s.status in {"scheduled", "publishing"}
        ]
        scheduled_headers = {
            _normalize_match_text(_strip_published_marker(s.existing_doc_header or s.doc_header))
            for s in active_sessions
            if (s.existing_doc_header or s.doc_header)
        }
        scheduled_titles = {
            _normalize_match_text(s.proposal.short_title)
            for s in active_sessions
            if s.proposal.short_title
        }

        by_date: dict[str, list[tuple[str, str]]] = {}
        seen_norm_entries: set[str] = set()
        for entry in entries:
            if entry.scheduled_dt is None:
                continue
            dkey = entry.scheduled_dt.strftime("%Y-%m-%d")
            hora = entry.scheduled_dt.strftime("%H:%M")
            norm_hdr = _normalize_match_text(_strip_published_marker(entry.header))
            norm_title = _normalize_match_text(entry.short_title)
            seen_norm_entries.add(norm_hdr)
            if entry.is_marked_published:
                by_date.setdefault(dkey, []).append(("pub", f"✅ {entry.header} ({hora} · publicada)"))
            elif norm_hdr in scheduled_headers or (norm_title and norm_title in scheduled_titles):
                by_date.setdefault(dkey, []).append(("queued", f"🕒 {entry.header} ({hora} · en cola)"))
            else:
                by_date.setdefault(dkey, []).append(
                    ("unscheduled", f"⚠️ {entry.header} ({hora} · SIN PROGRAMAR, usa /pautas)")
                )

        for sess in active_sessions:
            try:
                sdt = datetime.fromisoformat(sess.proposal.scheduled_time)
            except ValueError:
                continue
            dkey = sdt.strftime("%Y-%m-%d")
            label = sess.existing_doc_header or sess.doc_header or sess.proposal.short_title
            if _normalize_match_text(_strip_published_marker(label)) in seen_norm_entries:
                continue
            by_date.setdefault(dkey, []).append(
                ("queued", f"🕒 {label} ({sdt.strftime('%H:%M')} · en cola)")
            )

        lines = [
            "📅 <b>Calendario Editorial (próximos 14 días)</b>",
            "<i>🕒 En cola = el bot la publicará solo | ⚠️ Sin programar = solo escrita en el Doc | ⬜ Hueco libre</i>",
            "",
        ]
        for offset in range(14):
            day_dt = now + timedelta(days=offset)
            wd = day_dt.weekday()
            if wd == 6:  # Domingo: día de informe semanal
                lines.append(
                    f"📊 <b>{SPANISH_WEEKDAYS[wd]} {day_dt.strftime('%d/%m')}</b> — <i>Informe semanal de métricas</i>"
                )
                continue

            expected_slot = "MAIN (Reels)" if wd in {0, 2, 4} else "PRO_TIP"
            dkey = day_dt.strftime("%Y-%m-%d")
            items = by_date.get(dkey, [])
            if items:
                has_unscheduled = any(kind == "unscheduled" for kind, _ in items)
                has_queued = any(kind == "queued" for kind, _ in items)
                day_icon = "⚠️" if has_unscheduled and not has_queued else ("🕒" if has_queued else "✅")
                joined = "; ".join(html.escape(txt) for _, txt in items)
                lines.append(
                    f"{day_icon} <b>{SPANISH_WEEKDAYS[wd]} {day_dt.strftime('%d/%m')}</b> [{expected_slot}]: {joined}"
                )
            else:
                lines.append(
                    f"⬜ <b>{SPANISH_WEEKDAYS[wd]} {day_dt.strftime('%d/%m')}</b> [{expected_slot}]: <i>Hueco libre por pautar</i>"
                )

        await self._send_long_html_message("\n".join(lines))

    async def cmd_guion(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return

        topic = " ".join(context.args).strip() if context.args else ""
        if not topic:
            await update.effective_message.reply_text(
                "✍️ Indica el tema después del comando, por ejemplo:\n"
                "<code>/guion Beneficios de caminar después de comer</code>\n\n"
                "También puedes usar /sugerencias y pulsar el botón <b>📝 Guion</b> de cualquier idea.",
                parse_mode=ParseMode.HTML,
            )
            return

        await update.effective_message.reply_text(
            f"📝 Generando guion para: <b>{html.escape(topic)}</b>...",
            parse_mode=ParseMode.HTML,
        )
        try:
            await self._generate_and_send_script(topic)
        except Exception as exc:
            logger.exception("Error ejecutando /guion: %s", exc)
            await self.notify_error(f"Error generando guion: {exc}")

    async def cmd_metricas(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return

        now = self._get_reference_now()
        try:
            target_dt, period_label = resolve_metrics_reference_dt(context.args or [], now)
        except ValueError as exc:
            await update.effective_message.reply_text(
                f"⚠️ {html.escape(str(exc))}\n\n"
                "<b>Ejemplos de uso:</b>\n"
                "• <code>/metricas</code> — semana actual\n"
                "• <code>/metricas anterior</code> — semana pasada\n"
                "• <code>/metricas semana 3</code> — semana 3 del mes actual\n"
                "• <code>/metricas 2026-11-22</code> — semana que contiene esa fecha",
                parse_mode=ParseMode.HTML,
            )
            return

        await update.effective_message.reply_text(
            f"📊 Recopilando métricas de Instagram, Meta Ads y TikTok para <b>{html.escape(period_label)}</b>...",
            parse_mode=ParseMode.HTML,
        )
        try:
            await self.generate_and_save_weekly_report(reference_dt=target_dt)
        except Exception as exc:
            logger.exception("Error ejecutando /metricas: %s", exc)
            await self.notify_error(f"Error generando informe semanal de métricas: {exc}")

    def _resolve_capture_target_week(
        self,
        caption: str,
        media_group_id: str | None = None,
    ) -> tuple[datetime, str, bool, bool]:
        """Resolve target week for a TikTok stats screenshot; returns `(dt, label, is_current, explicit)`."""
        now = self._get_reference_now()
        current_key = format_tiktok_week_key(now)
        raw = caption.strip()
        explicit_dt: datetime | None = None
        explicit_label = ""

        if raw:
            lowered = raw.lower()
            if re.search(r"\b(?:semana\s+pasada|semana\s+anterior|anterior|pasada)\b", lowered):
                explicit_dt, explicit_label = resolve_metrics_reference_dt(["anterior"], now)
            else:
                week_match = re.search(
                    r"\bsemana\s*(\d{1,2})(?:\s+(\d{4}-\d{1,2}|\d{1,2}[/-]\d{4}))?\b",
                    lowered,
                )
                date_match = re.search(r"\b(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})\b", lowered)
                try:
                    if week_match:
                        args = [f"semana {week_match.group(1)}"]
                        if week_match.group(2):
                            args.append(week_match.group(2))
                        explicit_dt, explicit_label = resolve_metrics_reference_dt(args, now)
                    elif date_match:
                        explicit_dt, explicit_label = resolve_metrics_reference_dt([date_match.group(1)], now)
                except ValueError:
                    explicit_dt = None

        now_mono = time.monotonic()
        stale_keys = [k for k, (_, _, ts) in self._media_group_week_cache.items() if now_mono - ts > 120]
        for k in stale_keys:
            self._media_group_week_cache.pop(k, None)

        if explicit_dt is not None:
            if media_group_id:
                self._media_group_week_cache[media_group_id] = (explicit_dt, explicit_label, now_mono)
            return explicit_dt, explicit_label, format_tiktok_week_key(explicit_dt) == current_key, True

        if media_group_id and media_group_id in self._media_group_week_cache:
            cached_dt, cached_label, _ = self._media_group_week_cache[media_group_id]
            return cached_dt, cached_label, format_tiktok_week_key(cached_dt) == current_key, True

        target_dt, period_label = resolve_metrics_reference_dt([], now)
        return target_dt, period_label, True, False

    def _build_tiktok_batch_keyboard(
        self,
        *,
        week_key: str,
        batch_id: str,
        is_current_week: bool,
        has_saved: bool = True,
    ) -> InlineKeyboardMarkup:
        report_label = (
            "🔄 Actualizar informe de esta semana"
            if is_current_week
            else "🔄 Actualizar informe de esa semana"
        )
        rows: list[list[InlineKeyboardButton]] = [
            [InlineKeyboardButton(report_label, callback_data=f"tt_report:{week_key}")]
        ]
        if has_saved and batch_id:
            move_btn = (
                InlineKeyboardButton(
                    "📅 Mover lote a semana pasada",
                    callback_data=f"tt_mvb_prev:{week_key}:{batch_id}",
                )
                if is_current_week
                else InlineKeyboardButton(
                    "📅 Mover lote a semana actual",
                    callback_data=f"tt_mvb_curr:{week_key}:{batch_id}",
                )
            )
            rows.append([move_btn])
            rows.append(
                [
                    InlineKeyboardButton("📋 Ver captures", callback_data=f"tt_list:{week_key}"),
                    InlineKeyboardButton("🗑️ Descartar lote", callback_data=f"tt_delb:{week_key}:{batch_id}"),
                ]
            )
        else:
            rows.append([InlineKeyboardButton("📋 Ver captures", callback_data=f"tt_list:{week_key}")])
        return InlineKeyboardMarkup(rows)

    def _format_tiktok_batch_summary_html(
        self,
        *,
        captures: list[dict[str, Any]],
        period_label: str,
        week_key: str,
        total_week_captures: int,
        new_saved_count: int | None = None,
        skipped_duplicates: int = 0,
        rejected_count: int = 0,
        error_count: int = 0,
        moved_count: int | None = None,
    ) -> str:
        metric_labels = (
            ("views", "Vistas"),
            ("profile_views", "Vistas de perfil"),
            ("likes", "Me gusta"),
            ("comments", "Comentarios"),
            ("shares", "Compartidos"),
            ("followers_total", "Seguidores totales"),
            ("net_followers", "Seguidores netos"),
            ("avg_watch_time", "Tiempo medio"),
            ("full_video_watched_pct", "Video completo"),
        )
        merged_acc: dict[str, Any] = {}
        seen_videos: dict[str, dict[str, Any]] = {}
        for cap in captures:
            acc = cap.get("account_metrics") or {}
            for k, _ in metric_labels:
                val = acc.get(k)
                if val not in (None, "") and k not in merged_acc:
                    merged_acc[k] = val
            for vid in cap.get("videos") or []:
                if not isinstance(vid, dict):
                    continue
                title = str(vid.get("title") or "").strip()
                key = title.lower() or f"vid_{len(seen_videos)}"
                if key not in seen_videos:
                    seen_videos[key] = vid

        metric_parts: list[str] = []
        for field_key, label in metric_labels:
            val = merged_acc.get(field_key)
            if val not in (None, ""):
                formatted_val = f"{val:,}" if isinstance(val, int) else str(val)
                metric_parts.append(f"• {label}: <b>{html.escape(formatted_val)}</b>")

        video_lines: list[str] = []
        for vid in list(seen_videos.values())[:6]:
            title = str(vid.get("title") or "Video sin título").strip()
            v_views = vid.get("views")
            v_likes = vid.get("likes")
            extras = []
            if v_views is not None:
                extras.append(f"{v_views:,} vistas" if isinstance(v_views, int) else f"{v_views} vistas")
            if v_likes is not None:
                extras.append(f"{v_likes:,} likes" if isinstance(v_likes, int) else f"{v_likes} likes")
            detail = f" ({', '.join(extras)})" if extras else ""
            video_lines.append(f"  - {html.escape(title[:70])}{html.escape(detail)}")
        if len(seen_videos) > 6:
            video_lines.append(f"  <i>...y {len(seen_videos) - 6} video(s) más</i>")

        short_week = period_label.split("(")[0].strip() or period_label
        lines = [
            "📸 <b>Lote de captures de TikTok procesado</b>",
            f"🗓️ <b>Semana asignada:</b> <code>{html.escape(period_label)}</code> (<code>{html.escape(week_key)}</code>)",
        ]
        if moved_count is not None:
            lines.append(f"📅 <b>Captures movidos a esta semana:</b> <b>{moved_count}</b>")
        elif new_saved_count is not None:
            lines.append(f"✅ <b>Nuevos guardados en este lote:</b> <b>{new_saved_count}</b>")
        if skipped_duplicates:
            lines.append(f"♻️ <b>Captures duplicados omitidos:</b> <b>{skipped_duplicates}</b>")
        if rejected_count:
            lines.append(f"⚠️ <b>Imágenes descartadas (no eran estadísticas de TikTok):</b> <b>{rejected_count}</b>")
        if error_count:
            lines.append(f"❌ <b>Imágenes con error de lectura:</b> <b>{error_count}</b>")

        lines.append(
            f"📦 <b>Total acumulado en {html.escape(short_week)}:</b> <b>{total_week_captures}</b> capture(s)"
        )
        if metric_parts:
            lines.append("\n<b>Métricas de cuenta detectadas:</b>\n" + "\n".join(metric_parts))
        if video_lines:
            lines.append("\n<b>Videos detectados en el lote:</b>\n" + "\n".join(video_lines))
        lines.append(
            "\n<i>Cuando termines de subir tus captures, presiona abajo para generar/actualizar el informe semanal.</i>"
        )
        return "\n".join(lines)

    async def _analyze_single_capture_item(
        self,
        bot: Any,
        semaphore: asyncio.Semaphore,
        item: tuple[str, str, str, str | None],
    ) -> dict[str, Any]:
        tg_file_id, mime_type, caption, _ = item
        async with semaphore:
            try:
                tg_file = await bot.get_file(tg_file_id)
                raw_bytes = bytes(await tg_file.download_as_bytearray())
                img_hash = hashlib.sha256(raw_bytes).hexdigest()[:16]
                extraction = await asyncio.to_thread(
                    extract_tiktok_stats_from_image,
                    raw_bytes,
                    mime_type,
                    caption,
                    self.settings.gemini_api_key,
                    self.settings.gemini_model,
                )
                return {
                    "ok": True,
                    "extraction": extraction,
                    "image_sha256": img_hash,
                    "caption": caption,
                }
            except Exception as exc:
                logger.exception("Error analizando capture de TikTok (%s): %s", tg_file_id, exc)
                return {"ok": False, "error": str(exc)}

    async def _flush_capture_batch(self, chat_id: int, bot: Any) -> None:
        batch = self._capture_batches.pop(chat_id, None)
        if batch is None or not batch.items:
            return

        total_items = len(batch.items)
        week_num, _, _ = compute_month_week_info(batch.target_dt)
        week_key = format_tiktok_week_key(batch.target_dt)

        if batch.status_message is not None:
            try:
                await batch.status_message.edit_text(
                    f"📸 Analizando <b>{total_items}</b> capture(s) de TikTok con Gemini Vision "
                    f"para <code>{html.escape(batch.period_label)}</code>...",
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                pass

        semaphore = asyncio.Semaphore(4)
        results = await asyncio.gather(
            *(self._analyze_single_capture_item(bot, semaphore, item) for item in batch.items)
        )

        valid_payloads: list[dict[str, Any]] = []
        rejected_count = 0
        error_count = 0
        for res in results:
            if not res.get("ok"):
                error_count += 1
                continue
            extraction = res["extraction"]
            if not extraction.is_tiktok_analytics:
                rejected_count += 1
                continue
            payload = extraction.model_dump()
            payload["source_caption"] = res.get("caption", "")
            payload["image_sha256"] = res.get("image_sha256", "")
            valid_payloads.append(payload)

        added_ids: list[str] = []
        skipped_duplicates = 0
        total_week_captures = 0
        if valid_payloads:
            bucket, added_ids, skipped_duplicates = await asyncio.to_thread(
                append_tiktok_weekly_captures_batch,
                week_key,
                week_num=week_num,
                year=batch.target_dt.year,
                month=batch.target_dt.month,
                period_label=batch.period_label,
                captures_data=valid_payloads,
                state_path=self.settings.state_file_path,
            )
            total_week_captures = len(bucket.get("captures") or [])
        else:
            existing_bucket = await asyncio.to_thread(
                get_tiktok_weekly_snapshots,
                week_key,
                self.settings.state_file_path,
            )
            total_week_captures = len(existing_bucket.get("captures") or [])

        if added_ids:
            self._capture_batch_ids[batch.batch_id] = list(added_ids)

        if not valid_payloads and rejected_count > 0 and error_count == 0:
            final_text = (
                "⚠️ <b>Las imágenes enviadas no parecen captures de estadísticas de TikTok.</b>\n"
                "No se guardó ninguna métrica.\n\n"
                "Si deseas subir una pauta de video o imagen para publicar, súbela a Google Drive en la carpeta del mes."
            )
            reply_markup = None
        else:
            final_text = self._format_tiktok_batch_summary_html(
                captures=valid_payloads,
                period_label=batch.period_label,
                week_key=week_key,
                total_week_captures=total_week_captures,
                new_saved_count=len(added_ids),
                skipped_duplicates=skipped_duplicates,
                rejected_count=rejected_count,
                error_count=error_count,
            )
            reply_markup = self._build_tiktok_batch_keyboard(
                week_key=week_key,
                batch_id=batch.batch_id,
                is_current_week=batch.is_current_week,
                has_saved=bool(added_ids),
            )

        if batch.status_message is not None:
            try:
                await batch.status_message.edit_text(
                    final_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
                return
            except TelegramError:
                pass
        await bot.send_message(
            chat_id=chat_id,
            text=final_text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )

    async def _debounced_flush_capture_batch(self, chat_id: int, bot: Any) -> None:
        try:
            await asyncio.sleep(self.capture_batch_delay_seconds)
            await self._flush_capture_batch(chat_id, bot)
        except asyncio.CancelledError:
            return

    async def handle_admin_video_submission(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Accept a Telegram video (<=20 MB) with optional exact caption, propose schedule, and upload to Drive on approval."""
        if not self._is_authorized_admin(update):
            return
        message = update.effective_message
        if message is None:
            return

        video_obj = message.video or message.document
        if video_obj is None:
            return
        mime_type = str(getattr(video_obj, "mime_type", "") or "video/mp4")
        if not mime_type.startswith("video/"):
            return

        now = self._get_reference_now()
        year_str = now.strftime("%Y")
        month_str = now.strftime("%m")
        creds = self.settings.google_application_credentials

        async def _reply_too_big() -> None:
            drive_hint = ""
            try:
                res = await asyncio.to_thread(
                    ensure_current_month_folder,
                    self.settings.drive_root_folder_id,
                    year_str,
                    month_str,
                    creds,
                    True,
                )
                if res.folder_id:
                    pub_id = await asyncio.to_thread(
                        resolve_month_publications_folder_id,
                        res.folder_id,
                        creds,
                        create_if_missing=True,
                    )
                    pub_url = f"https://drive.google.com/drive/folders/{pub_id}"
                    drive_hint = f'\n\n📂 <a href="{pub_url}">Abrir carpeta Publicaciones ({year_str}/{month_str}) en Google Drive</a>'
            except Exception:
                pass
            await message.reply_text(
                "⚠️ Este video supera el límite de <b>20 MB</b> que permite descargar la API estándar de Telegram.\n"
                "Súbelo directamente a la carpeta <code>Publicaciones</code> de Google Drive para que lo detecte automáticamente."
                f"{drive_hint}",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

        file_size = getattr(video_obj, "file_size", None)
        if isinstance(file_size, int) and file_size > TELEGRAM_MAX_DOWNLOAD_BYTES:
            await _reply_too_big()
            return

        fixed_caption = (message.caption or "").strip()
        raw_name = str(getattr(video_obj, "file_name", "") or "").strip()
        if not raw_name:
            slug = re.sub(r"[^A-Za-z0-9ÁÉÍÓÚÜÑáéíóúüñ]+", "_", fixed_caption)[:32].strip("_")
            raw_name = f"{slug or 'video'}_{now.strftime('%Y%m%d_%H%M')}.mp4"
        elif "." not in Path(raw_name).name:
            raw_name = f"{raw_name}.mp4"

        status_msg = await message.reply_text(
            f"🎬 Recibí <code>{html.escape(raw_name)}</code>. Analizando video y armando la pauta...",
            parse_mode=ParseMode.HTML,
        )

        pending_dir = self.settings.state_file_path.parent / ".tg_pending_media"
        pending_dir.mkdir(parents=True, exist_ok=True)
        proposal_id = uuid.uuid4().hex[:10]
        ext = Path(raw_name).suffix or ".mp4"
        local_path = pending_dir / f"{proposal_id}{ext}"

        try:
            tg_file = await context.bot.get_file(video_obj.file_id)
            await tg_file.download_to_drive(custom_path=str(local_path))
        except TelegramError as tg_exc:
            local_path.unlink(missing_ok=True)
            if "too big" in str(tg_exc).lower():
                await status_msg.delete()
                await _reply_too_big()
                return
            await status_msg.edit_text(f"❌ No se pudo descargar el video desde Telegram: {tg_exc}")
            return
        except Exception as exc:
            local_path.unlink(missing_ok=True)
            await status_msg.edit_text(f"❌ Error descargando video de Telegram: {exc}")
            return

        try:
            resolution = await asyncio.to_thread(
                ensure_current_month_folder,
                self.settings.drive_root_folder_id,
                year_str,
                month_str,
                creds,
                True,
            )
            month_folder_id = resolution.folder_id or ""
            guidelines_text = (
                await asyncio.to_thread(get_monthly_guidelines, month_folder_id, creds)
                if month_folder_id
                else "=== PAUTAS DEL MES ==="
            )
        except Exception as exc:
            logger.warning("No se pudo resolver carpeta/Pautas al recibir video por Telegram: %s", exc)
            month_folder_id = ""
            guidelines_text = "=== PAUTAS DEL MES ==="

        file_metadata: dict[str, Any] = {
            "id": f"tg_pending_{proposal_id}",
            "name": raw_name,
            "mimeType": mime_type,
            "size": local_path.stat().st_size if local_path.is_file() else (file_size or 0),
            "pending_drive_upload": True,
            "local_media_path": str(local_path),
            "fixed_caption": fixed_caption,
        }

        occupied_slots = await asyncio.to_thread(
            get_scheduled_times_from_state,
            self.settings.state_file_path,
        )
        for existing in self.pending_proposals.values():
            if existing.status in {"pending", "scheduled", "publishing"}:
                occupied_slots.append(existing.proposal.scheduled_time)

        try:
            trends_brief = await asyncio.to_thread(
                fetch_social_trends_brief,
                now,
                self.settings.gemini_api_key,
                self.settings.gemini_model,
                False,
            )
        except Exception:
            trends_brief = ""

        perf_memory = ""
        try:
            mem_data = await asyncio.to_thread(get_performance_memory, self.settings.state_file_path)
            perf_memory = str(mem_data.get("winning_insights", "")).strip()
        except Exception:
            perf_memory = ""
        dm_learning_ctx = await asyncio.to_thread(self._load_dm_learning_context_sync)
        resources_ctx = await asyncio.to_thread(self._load_resources_context_sync)
        technical_note = await asyncio.to_thread(
            _inspect_video_technical_specs,
            local_path,
            file_metadata,
        )

        try:
            proposal = await asyncio.to_thread(
                generate_post_proposal,
                guidelines_text,
                file_metadata,
                now,
                self.settings.gemini_api_key,
                self.settings.gemini_model,
                occupied_slots,
                local_path,
                trends_brief,
                perf_memory,
                None,
                dm_learning_ctx,
                self.settings.website_url,
                resources_ctx,
                fixed_caption=fixed_caption,
            )
        except Exception as exc:
            local_path.unlink(missing_ok=True)
            logger.exception("Error analizando video enviado por Telegram '%s': %s", raw_name, exc)
            await status_msg.edit_text(f"❌ No se pudo armar la pauta para <code>{html.escape(raw_name)}</code>: {exc}", parse_mode=ParseMode.HTML)
            return

        session = ProposalSession(
            proposal_id=proposal_id,
            month_folder_id=month_folder_id,
            file_metadata=file_metadata,
            guidelines_text=guidelines_text,
            proposal=proposal,
            technical_note=technical_note,
            location_label="California",
            initial_dm_message=proposal.dm_message,
        )
        self.pending_proposals[proposal_id] = session
        try:
            await status_msg.delete()
        except Exception:
            pass
        note = (
            "Caption conservado exactamente como lo enviaste."
            if fixed_caption
            else ""
        )
        await self._send_session_card(
            session,
            header="🎬 Nueva pauta armada desde video de Telegram",
            ai_note=note,
            reply_markup=self._build_session_keyboard(session),
        )

    async def handle_admin_media_capture(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Queue incoming TikTok Analytics screenshots into a debounced per-chat batch."""
        if not self._is_authorized_admin(update):
            return
        message = update.effective_message
        chat = update.effective_chat
        if message is None or chat is None:
            return

        tg_file_id = ""
        mime_type = "image/jpeg"
        if message.photo:
            tg_file_id = message.photo[-1].file_id
        elif message.document and str(message.document.mime_type or "").startswith("image/"):
            tg_file_id = message.document.file_id
            mime_type = str(message.document.mime_type or "image/jpeg")
        else:
            return

        chat_id = int(chat.id)
        caption = str(message.caption or "").strip()
        media_group_id = getattr(message, "media_group_id", None)
        target_dt, period_label, is_current_week, has_explicit = self._resolve_capture_target_week(
            caption,
            media_group_id=media_group_id,
        )

        batch = self._capture_batches.get(chat_id)
        if batch is None:
            batch = CaptureBatch(
                batch_id=uuid.uuid4().hex[:8],
                chat_id=chat_id,
                target_dt=target_dt,
                period_label=period_label,
                is_current_week=is_current_week,
                has_explicit_week=has_explicit,
            )
            self._capture_batches[chat_id] = batch
        elif has_explicit and not batch.has_explicit_week:
            batch.target_dt = target_dt
            batch.period_label = period_label
            batch.is_current_week = is_current_week
            batch.has_explicit_week = True

        batch.items.append((tg_file_id, mime_type, caption, media_group_id))
        count = len(batch.items)
        now_mono = time.monotonic()

        if batch.status_message is None:
            batch.status_message = await message.reply_text(
                f"📸 Recibiendo captures de TikTok (<b>{count}</b>)... esperando un momento por si envías más.",
                parse_mode=ParseMode.HTML,
            )
            batch.last_status_edit = now_mono
        elif count in {2, 5, 10, 15, 20, 30} or (now_mono - batch.last_status_edit >= 1.0):
            try:
                await batch.status_message.edit_text(
                    f"📸 Recibiendo captures de TikTok (<b>{count}</b> en cola)... esperando un momento a que termines.",
                    parse_mode=ParseMode.HTML,
                )
                batch.last_status_edit = now_mono
            except TelegramError:
                pass

        if batch.flush_task is not None and not batch.flush_task.done():
            batch.flush_task.cancel()
        batch.flush_task = asyncio.create_task(
            self._debounced_flush_capture_batch(chat_id, context.bot)
        )

    async def _handle_tiktok_capture_callback(
        self,
        update: Update,
        query: Any,
        action: str,
        target_id: str,
    ) -> None:
        now = self._get_reference_now()
        current_week_key = format_tiktok_week_key(now)

        if action == "tt_report":
            week_key = target_id.strip()
            try:
                target_dt, period_label = parse_tiktok_week_key(week_key, tz=self.settings.tzinfo)
            except ValueError as exc:
                await query.message.reply_text(f"⚠️ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
                return
            await query.message.reply_text(
                f"📊 Generando/actualizando informe semanal de <b>{html.escape(period_label)}</b> "
                "(incluyendo captures de TikTok)...",
                parse_mode=ParseMode.HTML,
            )
            try:
                await self.generate_and_save_weekly_report(reference_dt=target_dt)
            except Exception as exc:
                logger.exception("Error actualizando informe semanal desde capture: %s", exc)
                await self.notify_error(f"Error actualizando informe semanal: {exc}")
            return

        if action in {"tt_mvb_prev", "tt_mvb_curr"}:
            if ":" not in target_id:
                return
            source_week_key, batch_id = target_id.split(":", 1)
            capture_ids = self._capture_batch_ids.get(batch_id) or []
            if not capture_ids:
                await query.message.reply_text(
                    "ℹ️ Este lote pertenece a una sesión anterior o ya fue movido. Usa /captures para revisar o limpiar esa semana."
                )
                return
            arg = ["anterior"] if action == "tt_mvb_prev" else []
            target_dt, period_label = resolve_metrics_reference_dt(arg, now)
            target_week_num, _, _ = compute_month_week_info(target_dt)
            target_week_key = format_tiktok_week_key(target_dt)

            moved_count = await asyncio.to_thread(
                move_tiktok_weekly_captures_batch,
                source_week_key,
                capture_ids,
                target_week_key=target_week_key,
                week_num=target_week_num,
                year=target_dt.year,
                month=target_dt.month,
                period_label=period_label,
                state_path=self.settings.state_file_path,
            )
            if moved_count <= 0:
                await query.message.reply_text("⚠️ No encontré los captures de este lote para moverlos.")
                return

            bucket = await asyncio.to_thread(
                get_tiktok_weekly_snapshots,
                target_week_key,
                self.settings.state_file_path,
            )
            all_caps = [c for c in (bucket.get("captures") or []) if isinstance(c, dict)]
            id_set = set(capture_ids)
            moved_caps = [c for c in all_caps if str(c.get("capture_id", "")) in id_set]
            await query.edit_message_text(
                self._format_tiktok_batch_summary_html(
                    captures=moved_caps,
                    period_label=period_label,
                    week_key=target_week_key,
                    total_week_captures=len(all_caps),
                    moved_count=moved_count,
                ),
                parse_mode=ParseMode.HTML,
                reply_markup=self._build_tiktok_batch_keyboard(
                    week_key=target_week_key,
                    batch_id=batch_id,
                    is_current_week=(target_week_key == current_week_key),
                    has_saved=True,
                ),
            )
            return

        if action == "tt_delb":
            if ":" not in target_id:
                return
            week_key, batch_id = target_id.split(":", 1)
            capture_ids = self._capture_batch_ids.pop(batch_id, [])
            if not capture_ids:
                await query.message.reply_text(
                    "ℹ️ Este lote pertenece a una sesión anterior o ya fue descartado. Usa /captures para limpiar la semana."
                )
                return
            removed_count = await asyncio.to_thread(
                remove_tiktok_weekly_captures_batch,
                week_key,
                capture_ids,
                self.settings.state_file_path,
            )
            await query.edit_message_text(
                f"🗑️ Lote descartado: se eliminaron <b>{removed_count}</b> capture(s) de <code>{html.escape(week_key)}</code>.",
                parse_mode=ParseMode.HTML,
            )
            return

        if action in {"tt_mv_prev", "tt_mv_curr"}:
            if ":" not in target_id:
                return
            source_week_key, capture_id = target_id.split(":", 1)
            arg = ["anterior"] if action == "tt_mv_prev" else []
            target_dt, period_label = resolve_metrics_reference_dt(arg, now)
            target_week_num, _, _ = compute_month_week_info(target_dt)
            target_week_key = format_tiktok_week_key(target_dt)
            moved = await asyncio.to_thread(
                move_tiktok_weekly_capture,
                source_week_key,
                capture_id,
                target_week_key=target_week_key,
                week_num=target_week_num,
                year=target_dt.year,
                month=target_dt.month,
                period_label=period_label,
                state_path=self.settings.state_file_path,
            )
            await query.edit_message_text(
                f"📅 Capture movido a <code>{html.escape(period_label)}</code>."
                if moved
                else "⚠️ No encontré ese capture para moverlo."
            )
            return

        if action == "tt_del":
            if ":" not in target_id:
                return
            week_key, capture_id = target_id.split(":", 1)
            removed = await asyncio.to_thread(
                remove_tiktok_weekly_capture,
                week_key,
                capture_id,
                self.settings.state_file_path,
            )
            if removed:
                await query.edit_message_text("🗑️ Capture descartado y eliminado de la semana.")
            else:
                await query.edit_message_text("ℹ️ Ese capture ya había sido eliminado.")
            return

        if action == "tt_clear":
            week_key = target_id.strip()
            removed_count = await asyncio.to_thread(
                clear_tiktok_weekly_captures,
                week_key,
                self.settings.state_file_path,
            )
            await query.message.reply_text(
                f"🧹 Se eliminaron <b>{removed_count}</b> capture(s) de <code>{html.escape(week_key)}</code>.",
                parse_mode=ParseMode.HTML,
            )
            return

        if action == "tt_list":
            week_key = target_id.strip()
            bucket = await asyncio.to_thread(
                get_tiktok_weekly_snapshots,
                week_key,
                self.settings.state_file_path,
            )
            captures = [c for c in (bucket.get("captures") or []) if isinstance(c, dict)]
            if not captures:
                await query.message.reply_text(
                    f"ℹ️ No hay captures guardados para <code>{html.escape(week_key)}</code>.",
                    parse_mode=ParseMode.HTML,
                )
                return
            lines = [
                f"📋 <b>Captures de TikTok en {html.escape(str(bucket.get('period_label') or week_key))}</b> ({len(captures)}):"
            ]
            for idx, cap in enumerate(captures[:15], start=1):
                summary = str(cap.get("raw_summary") or cap.get("screen_type") or "Capture").strip()
                lines.append(f"{idx}. <code>{html.escape(str(cap.get('capture_id', '')))}</code> — {html.escape(summary[:120])}")
            if len(captures) > 15:
                lines.append(f"<i>...y {len(captures) - 15} capture(s) más</i>")
            await query.message.reply_text(
                "\n".join(lines),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🔄 Actualizar informe de esta semana",
                                callback_data=f"tt_report:{week_key}",
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "🧹 Limpiar captures de esta semana",
                                callback_data=f"tt_clear:{week_key}",
                            )
                        ],
                    ]
                ),
            )

    async def cmd_captures(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Show saved TikTok Analytics screenshots for current and previous weeks."""
        if not self._is_authorized_admin(update):
            return

        now = self._get_reference_now()
        curr_dt, curr_label = resolve_metrics_reference_dt([], now)
        prev_dt, prev_label = resolve_metrics_reference_dt(["anterior"], now)
        curr_key = format_tiktok_week_key(curr_dt)
        prev_key = format_tiktok_week_key(prev_dt)

        curr_bucket = await asyncio.to_thread(get_tiktok_weekly_snapshots, curr_key, self.settings.state_file_path)
        prev_bucket = await asyncio.to_thread(get_tiktok_weekly_snapshots, prev_key, self.settings.state_file_path)
        curr_caps = [c for c in (curr_bucket.get("captures") or []) if isinstance(c, dict)]
        prev_caps = [c for c in (prev_bucket.get("captures") or []) if isinstance(c, dict)]

        lines = [
            "📸 <b>Captures de estadísticas de TikTok</b>",
            f"• <b>Semana actual</b> (<code>{html.escape(curr_label)}</code>): <b>{len(curr_caps)}</b> capture(s)",
            f"• <b>Semana pasada</b> (<code>{html.escape(prev_label)}</code>): <b>{len(prev_caps)}</b> capture(s)",
            "",
            "<i>Para agregar más, envía las fotos directo a este chat (si corresponden a la semana pasada, pon 'semana pasada' en el pie de foto o muévelas con el botón).</i>",
        ]
        buttons: list[list[InlineKeyboardButton]] = []
        if curr_caps:
            buttons.append(
                [
                    InlineKeyboardButton("🔄 Informe semana actual", callback_data=f"tt_report:{curr_key}"),
                    InlineKeyboardButton("🧹 Limpiar actual", callback_data=f"tt_clear:{curr_key}"),
                ]
            )
        if prev_caps:
            buttons.append(
                [
                    InlineKeyboardButton("🔄 Informe semana pasada", callback_data=f"tt_report:{prev_key}"),
                    InlineKeyboardButton("🧹 Limpiar pasada", callback_data=f"tt_clear:{prev_key}"),
                ]
            )
        await update.effective_message.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
        )

    async def cmd_mensajes(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return

        await update.effective_message.reply_text(
            "📩 Revisando mensajes directos y solicitudes de mensajes en Instagram (últimos 30 días)..."
        )
        try:
            forwarded, total_found, threads_count, error_msg = await self._poll_instagram_dms_detailed(
                limit_conversations=25,
                since_minutes=43200,
            )
        except Exception as exc:
            logger.exception("Error ejecutando /mensajes: %s", exc)
            await self.notify_error(f"Error consultando mensajes de Instagram: {exc}")
            return

        if error_msg:
            await update.effective_message.reply_text(
                "⚠️ <b>No se pudieron consultar los DMs/Solicitudes desde la API de Meta:</b>\n"
                f"<code>{html.escape(error_msg)}</code>\n\n"
                "<b>Qué revisar en Meta / Instagram:</b>\n"
                "1. En la app de Instagram: <i>Configuración → Mensajes y respuestas a historias → Controles de mensajes → Herramientas conectadas → Permitir acceso a los mensajes</i> (activado).\n"
                "2. En Meta App Dashboard: permiso <code>instagram_manage_messages</code> (o <code>pages_messaging</code>) con <b>Acceso avanzado</b> y app en modo <b>Live</b>.\n"
                "3. Webhook suscrito a <code>comments</code>, <code>messages</code> y <code>standby</code>.\n\n"
                "ℹ️ <i>El flujo automático principal (Private Reply + respuesta pública por palabra clave en comentarios) funciona sin App Review y sigue activo.</i>",
                parse_mode=ParseMode.HTML,
            )
            return

        pending_in_memory = len(
            [s for s in self.pending_ig_interactions.values() if s.status == "pending"]
        )
        if forwarded > 0:
            await update.effective_message.reply_text(
                f"✅ Se detectaron y enviaron <b>{forwarded}</b> mensaje(s)/solicitud(es) pendiente(s) con sugerencias de respuesta "
                f"(hilos leídos desde Meta: {threads_count}).",
                parse_mode=ParseMode.HTML,
            )
            return

        extra = (
            f" Ya tienes <b>{pending_in_memory}</b> tarjeta(s) pendiente(s) arriba sin responder/ignorar."
            if pending_in_memory > 0
            else ""
        )
        diag_note = (
            "\n\n⚠️ <b>Meta devolvió 0 conversaciones por API.</b> Si ves solicitudes abiertas en la app de Instagram, "
            "casi siempre significa una de estas 3 cosas:\n"
            "• Tu App en <code>developers.facebook.com</code> sigue en <b>Modo Desarrollo</b> o con <b>Acceso Estándar</b> en <code>instagram_manage_messages</code> (Meta oculta mensajes de cuentas públicas que no sean Testers hasta aprobar <i>App Review / Acceso Avanzado</i>).\n"
            "• La solicitud está en <i>Solicitudes ocultas/spam</i> o lleva >30 días sin actividad (Meta no la expone por API).\n"
            "• En Instagram móvil: <i>Herramientas conectadas → Permitir acceso a los mensajes</i>.\n\n"
            "ℹ️ <i>Mientras tanto, el flujo automático principal (Private Reply + respuesta pública por palabra clave en comentarios) funciona sin App Review y sigue activo.</i>"
            if threads_count == 0
            else "\n\n<i>Nota: Meta solo expone solicitudes activas de los últimos 30 días y requiere tener activado 'Permitir acceso a los mensajes' en Instagram.</i>"
        )
        await update.effective_message.reply_text(
            f"✅ Revisión completada: no hay mensajes o solicitudes nuevas sin procesar "
            f"(hilos devueltos por Meta: <b>{threads_count}</b> | sin responder detectados: <b>{total_found}</b>).{extra}{diag_note}",
            parse_mode=ParseMode.HTML,
        )

    def _format_ig_interaction_html(self, session: IgInteractionSession) -> str:
        kind_badge = (
            "💬 <b>Nuevo Comentario en Instagram</b>"
            if session.interaction_type == "COMMENT"
            else "📩 <b>Nuevo Mensaje Directo (DM) en Instagram</b>"
        )
        lines = [
            kind_badge,
            f"👤 <b>De:</b> <code>{html.escape(session.sender_label)}</code>",
        ]
        if session.reasoning:
            lines.append(f"🎯 <b>Intención:</b> <i>{html.escape(session.reasoning)}</i>")
        if session.post_context:
            lines.append(f"🖼️ <b>Publicación:</b> <i>{html.escape(session.post_context)}</i>")
        lines.extend(
            [
                "",
                "📝 <b>Mensaje exacto:</b>",
                f"<blockquote>{html.escape(session.message_text)}</blockquote>",
            ]
        )
        if session.status == "replied":
            lines.extend(
                [
                    "",
                    f"✅ <b>Respondido por {html.escape(session.handled_by or 'Admin')}:</b>",
                    f"<i>{html.escape(session.sent_reply_text)}</i>",
                ]
            )
            return "\n".join(lines)
        if session.status == "ignored":
            lines.extend(
                [
                    "",
                    f"🚫 <i>Marcado como ignorado por {html.escape(session.handled_by or 'Admin')}.</i>",
                ]
            )
            return "\n".join(lines)

        lines.append("\n🤖 <b>Opciones sugeridas:</b>")
        for idx, opt in enumerate(session.suggested_replies, start=1):
            lines.append(f"<b>{idx}.</b> {html.escape(opt)}")
        return "\n".join(lines)

    def _build_ig_interaction_keyboard(
        self,
        session: IgInteractionSession,
    ) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = []
        for idx in range(len(session.suggested_replies)):
            rows.append(
                [
                    InlineKeyboardButton(
                        f"💬 Enviar Opción {idx + 1}",
                        callback_data=f"ig_reply_send:{session.interaction_id}:{idx}",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    "✏️ Refinar con IA",
                    callback_data=f"ig_reply_refine:{session.interaction_id}",
                ),
                InlineKeyboardButton(
                    "🔄 Regenerar desde cero",
                    callback_data=f"ig_reply_regen:{session.interaction_id}",
                ),
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "✍️ Escribir respuesta manual",
                    callback_data=f"ig_reply_custom:{session.interaction_id}",
                ),
                InlineKeyboardButton(
                    "🚫 Ignorar",
                    callback_data=f"ig_reply_ignore:{session.interaction_id}",
                ),
            ]
        )
        return InlineKeyboardMarkup(rows)

    async def _sync_ig_interaction_cards(self, session: IgInteractionSession) -> None:
        if self.application is None:
            return
        text = self._format_ig_interaction_html(session)
        markup = (
            self._build_ig_interaction_keyboard(session)
            if session.status == "pending"
            else None
        )
        for chat_id, msg_id in session.admin_messages.items():
            try:
                await self.application.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                logger.warning(
                    "No se pudo actualizar tarjeta IG (%s) en chat_id=%s: %s",
                    session.interaction_id,
                    chat_id,
                    exc,
                )

    async def handle_incoming_ig_interaction(
        self,
        *,
        interaction_type: str,
        event_id: str,
        sender_id: str,
        sender_username: str,
        message_text: str,
        media_id: str = "",
    ) -> None:
        """Notify admins about an incoming non-keyword IG comment or DM with AI reply drafts."""
        if not event_id or not message_text.strip():
            return
        already_done = await asyncio.to_thread(
            is_comment_processed,
            event_id,
            self.settings.state_file_path,
        )
        if already_done:
            return

        for existing in self.pending_ig_interactions.values():
            if existing.event_id == event_id:
                return

        meta_token = await asyncio.to_thread(self._get_effective_meta_token)
        sender_label = (
            f"@{sender_username.lstrip('@')}" if sender_username.strip() else ""
        )
        if not sender_label and sender_id:
            profile = await fetch_instagram_user_profile(meta_token, sender_id)
            if profile.get("username"):
                sender_label = f"@{profile['username'].lstrip('@')}"
            elif profile.get("name"):
                sender_label = f"{profile['name']} (ID {sender_id})"
        if not sender_label:
            sender_label = f"Usuario {sender_id or 'desconocido'}"

        post_context = ""
        normalized_type = "DM" if interaction_type.upper() == "DM" else "COMMENT"
        if normalized_type == "COMMENT" and media_id:
            media_ctx = await fetch_instagram_media_context(meta_token, media_id)
            parts = []
            if media_ctx.get("media_type"):
                parts.append(media_ctx["media_type"])
            if media_ctx.get("caption"):
                caption_snippet = media_ctx["caption"].replace("\n", " ")[:140]
                parts.append(f'"{caption_snippet}"')
            if media_ctx.get("permalink"):
                parts.append(media_ctx["permalink"])
            post_context = " — ".join(parts)

        suggestions: IgReplySuggestions = await asyncio.to_thread(
            generate_ig_reply_suggestions,
            interaction_type=normalized_type,
            sender_label=sender_label,
            message_text=message_text.strip(),
            post_context=post_context,
            api_key=self.settings.gemini_api_key,
            model=self.settings.gemini_model,
        )

        interaction_id = uuid.uuid4().hex[:10]
        session = IgInteractionSession(
            interaction_id=interaction_id,
            event_id=event_id,
            interaction_type=normalized_type,
            sender_id=sender_id,
            sender_label=sender_label,
            message_text=message_text.strip(),
            media_id=media_id,
            post_context=post_context,
            suggested_replies=list(suggestions.options),
            reasoning=suggestions.intent_summary,
        )
        self.pending_ig_interactions[interaction_id] = session
        sent_map = await self._broadcast_admin_message(
            self._format_ig_interaction_html(session),
            reply_markup=self._build_ig_interaction_keyboard(session),
        )
        session.admin_messages = sent_map
        logger.info(
            "Interacción IG (%s) de %s enviada a %d chat(s) admin (interaction_id=%s).",
            normalized_type,
            sender_label,
            len(sent_map),
            interaction_id,
        )

    async def _send_ig_interaction_reply(
        self,
        session: IgInteractionSession,
        reply_text: str,
        *,
        actor_name: str,
        reply_message: Any | None = None,
    ) -> None:
        meta_token = await asyncio.to_thread(self._get_effective_meta_token)
        try:
            if session.interaction_type == "COMMENT":
                await send_instagram_comment_reply(
                    access_token=meta_token,
                    comment_id=session.event_id,
                    reply_text=reply_text,
                )
            else:
                await send_instagram_dm(
                    ig_user_id=self.settings.ig_user_id,
                    access_token=meta_token,
                    recipient_id=session.sender_id,
                    message_text=reply_text,
                )
        except Exception as exc:
            logger.error(
                "Error enviando respuesta IG (%s, %s): %s",
                session.interaction_type,
                session.event_id,
                exc,
            )
            err_msg = f"❌ No se pudo enviar la respuesta a Instagram: {exc}"
            if reply_message is not None:
                await reply_message.reply_text(err_msg)
            else:
                await self.notify_error(err_msg)
            return

        await asyncio.to_thread(
            mark_comment_processed,
            session.event_id,
            session.media_id or session.interaction_type,
            session.sender_label,
            session.interaction_type == "DM",
            session.interaction_type == "COMMENT",
            self.settings.state_file_path,
        )
        session.status = "replied"
        session.handled_by = actor_name
        session.sent_reply_text = reply_text
        await self._sync_ig_interaction_cards(session)
        if reply_message is not None:
            await reply_message.reply_text(
                f"✅ Respuesta enviada en Instagram por {actor_name}."
            )

    async def _handle_ig_reply_callback(
        self,
        update: Update,
        query: Any,
        action: str,
        target_id: str,
    ) -> None:
        actor = self._resolve_admin_actor_name(update)
        if action == "ig_reply_send":
            if ":" not in target_id:
                return
            interaction_id, idx_raw = target_id.split(":", 1)
            session = self.pending_ig_interactions.get(interaction_id)
            if session is None:
                await query.message.reply_text("ℹ️ Esta interacción ya expiró de memoria.")
                return
            if session.status != "pending":
                await query.message.reply_text(
                    f"ℹ️ Ya fue gestionada por {session.handled_by or 'otro administrador'}."
                )
                return
            try:
                opt_idx = int(idx_raw)
                chosen = session.suggested_replies[opt_idx]
            except (ValueError, IndexError):
                await query.message.reply_text("⚠️ Opción de respuesta inválida.")
                return
            await self._send_ig_interaction_reply(session, chosen, actor_name=actor)
            return

        session = self.pending_ig_interactions.get(target_id)
        if session is None:
            await query.message.reply_text("ℹ️ Esta interacción ya expiró de memoria.")
            return
        if session.status != "pending":
            await query.message.reply_text(
                f"ℹ️ Ya fue gestionada por {session.handled_by or 'otro administrador'}."
            )
            return

        if action == "ig_reply_refine":
            chat_id = (
                update.effective_chat.id
                if update.effective_chat
                else self.settings.telegram_admin_chat_id
            )
            self.awaiting_ig_reply_by_chat.pop(chat_id, None)
            self.awaiting_ig_refine_by_chat[chat_id] = target_id
            await query.message.reply_text(
                f"✏️ Escribe cómo quieres ajustar las opciones para <b>{html.escape(session.sender_label)}</b> "
                "(por ejemplo: <i>'toma la opción 2, hazla más corta y menciona que atendemos de lunes a viernes'</i>):",
                parse_mode=ParseMode.HTML,
            )
            return

        if action == "ig_reply_regen":
            regenerated: IgReplySuggestions = await asyncio.to_thread(
                generate_ig_reply_suggestions,
                interaction_type="DM" if session.interaction_type == "DM" else "COMMENT",
                sender_label=session.sender_label,
                message_text=session.message_text,
                post_context=session.post_context,
                previous_options=session.suggested_replies,
                regenerate=True,
                api_key=self.settings.gemini_api_key,
                model=self.settings.gemini_model,
            )
            session.suggested_replies = list(regenerated.options)
            session.reasoning = regenerated.intent_summary
            await self._sync_ig_interaction_cards(session)
            return

        if action == "ig_reply_custom":
            chat_id = (
                update.effective_chat.id
                if update.effective_chat
                else self.settings.telegram_admin_chat_id
            )
            self.awaiting_ig_refine_by_chat.pop(chat_id, None)
            self.awaiting_ig_reply_id = target_id
            self.awaiting_ig_reply_by_chat[chat_id] = target_id
            await query.message.reply_text(
                f"✍️ Escribe ahora tu respuesta manual exacta para <b>{html.escape(session.sender_label)}</b> "
                "(el próximo mensaje que envíes se publicará directamente en Instagram):",
                parse_mode=ParseMode.HTML,
            )
            return

        if action == "ig_reply_ignore":
            await asyncio.to_thread(
                mark_comment_processed,
                session.event_id,
                session.media_id or session.interaction_type,
                session.sender_label,
                False,
                False,
                self.settings.state_file_path,
            )
            session.status = "ignored"
            session.handled_by = actor
            if self.awaiting_ig_reply_id == target_id:
                self.awaiting_ig_reply_id = None
            for k_cid in [k for k, v in self.awaiting_ig_reply_by_chat.items() if v == target_id]:
                self.awaiting_ig_reply_by_chat.pop(k_cid, None)
            for k_cid in [k for k, v in self.awaiting_ig_refine_by_chat.items() if v == target_id]:
                self.awaiting_ig_refine_by_chat.pop(k_cid, None)
            await self._sync_ig_interaction_cards(session)

    async def _poll_instagram_dms_detailed(
        self,
        *,
        limit_conversations: int = 20,
        since_minutes: int = 4320,
    ) -> tuple[int, int, int, str | None]:
        """Poll Instagram Conversations API and return `(forwarded, total_found, threads_count, error_msg)`."""
        meta_token = await asyncio.to_thread(self._get_effective_meta_token)
        recent_dms, threads_count, error_msg = await fetch_instagram_dm_messages_detailed(
            ig_user_id=self.settings.ig_user_id,
            access_token=meta_token,
            limit_conversations=limit_conversations,
            since_minutes=since_minutes,
        )
        if error_msg:
            return 0, 0, threads_count, error_msg

        forwarded = 0
        for dm in recent_dms:
            event_id = dm.get("event_id", "")
            if not event_id:
                continue
            already_done = await asyncio.to_thread(
                is_comment_processed,
                event_id,
                self.settings.state_file_path,
            )
            if already_done or any(
                s.event_id == event_id for s in self.pending_ig_interactions.values()
            ):
                continue
            await self.handle_incoming_ig_interaction(
                interaction_type="DM",
                event_id=event_id,
                sender_id=dm.get("sender_id", ""),
                sender_username=dm.get("sender_username", ""),
                message_text=dm.get("message_text", ""),
                media_id="",
            )
            forwarded += 1
        return forwarded, len(recent_dms), threads_count, None

    async def poll_instagram_dms(self) -> int:
        """Poll Instagram Conversations API to catch DMs and Message Requests not delivered by webhook."""
        forwarded, _, _, _ = await self._poll_instagram_dms_detailed()
        return forwarded

    async def poll_instagram_comments(self) -> int:
        """Poll recent IG posts' comments as resilient fallback when Meta comment webhooks don't arrive."""
        meta_token = await asyncio.to_thread(self._get_effective_meta_token)
        state = await asyncio.to_thread(load_state, self.settings.state_file_path)
        media_posts = state.get("media_posts", {})
        ordered_state_mids = [
            mid
            for mid, _ in sorted(
                media_posts.items(),
                key=lambda kv: str((kv[1] or {}).get("published_at", "")),
                reverse=True,
            )[:12]
        ]
        recent_ig = await fetch_recent_instagram_media(
            ig_user_id=self.settings.ig_user_id,
            access_token=meta_token,
            limit=10,
        )
        recent_mids = [str(m.get("id", "")).strip() for m in recent_ig if m.get("id")]
        candidate_mids = ordered_state_mids + [m for m in recent_mids if m not in ordered_state_mids]
        if not candidate_mids:
            return 0

        comments = await fetch_media_comments_for_polling(
            media_ids=candidate_mids[:15],
            ig_user_id=self.settings.ig_user_id,
            access_token=meta_token,
            since_hours=72,
        )
        processed_count = 0
        for item in comments:
            cid = item.get("comment_id", "")
            if not cid:
                continue
            already_done = await asyncio.to_thread(
                is_comment_processed,
                cid,
                self.settings.state_file_path,
            )
            if already_done or any(
                s.event_id == cid for s in self.pending_ig_interactions.values()
            ):
                continue
            await _process_comment_event(
                settings=self.settings,
                comment_id=cid,
                media_id=item.get("media_id", ""),
                comment_text=item.get("text", ""),
                username=item.get("username", ""),
                from_id=item.get("from_id", ""),
                interaction_callback=self.handle_incoming_ig_interaction,
            )
            processed_count += 1
        return processed_count

    async def check_meta_token_health(
        self,
        *,
        notify_always: bool = False,
        target_chat_id: int | None = None,
    ) -> MetaTokenStatus:
        """Inspect META_ACCESS_TOKEN expiry, auto-extend when possible, and alert tech admin if needed."""
        current_token = await asyncio.to_thread(self._get_effective_meta_token)
        env_token = self.settings.meta_access_token.strip()
        status = await check_and_refresh_meta_token(
            access_token=current_token,
            app_id=self.settings.meta_app_id,
            app_secret=self.settings.meta_app_secret,
            state_path=self.settings.state_file_path,
            warn_days_threshold=7,
            source_env_token=env_token,
        )
        if not status.is_valid and env_token and current_token.strip() != env_token:
            await asyncio.to_thread(clear_meta_auth_state, self.settings.state_file_path)
            status = await check_and_refresh_meta_token(
                access_token=env_token,
                app_id=self.settings.meta_app_id,
                app_secret=self.settings.meta_app_secret,
                state_path=self.settings.state_file_path,
                warn_days_threshold=7,
                source_env_token=env_token,
            )
        self.last_meta_token_status = status
        today_key = self._get_reference_now().strftime("%Y-%m-%d")

        expires_iso = (
            datetime.fromtimestamp(status.expires_at, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            if status.expires_at > 0
            else "N/A"
        )
        needs_warning = (
            not status.is_permanent
            and status.days_remaining is not None
            and status.days_remaining <= 7
        )

        if status.refreshed:
            sent_id = await self._send_tech_admin_message(
                "🔄 <b>META_ACCESS_TOKEN renovado automáticamente</b>\n\n"
                f"• Nuevo vencimiento estimado: <b>{status.days_remaining} días</b> "
                f"(<code>{html.escape(expires_iso)}</code>)\n"
                "• Guardado automáticamente en <code>state.json</code>.",
                target_chat_id=target_chat_id,
            )
            if sent_id is not None:
                self.notified_meta_token_day = today_key
            return status

        should_alert = (
            not status.is_valid or needs_warning or notify_always
        )
        if should_alert and (notify_always or self.notified_meta_token_day != today_key):
            if not status.is_valid:
                header = "🚨 <b>ALERTA: META_ACCESS_TOKEN inválido o vencido</b>"
            elif needs_warning:
                header = (
                    f"⚠️ <b>ALERTA PREVENTIVA: META_ACCESS_TOKEN vence en {status.days_remaining} día(s)</b>"
                )
            else:
                header = "🔐 <b>Estado de META_ACCESS_TOKEN</b>"

            days_text = (
                "No expira (System User Token permanente)"
                if status.is_permanent
                else (
                    f"{status.days_remaining} días restantes ({expires_iso})"
                    if status.days_remaining is not None
                    else "Sin fecha reportada por Meta"
                )
            )
            hint_lines: list[str] = []
            if not status.is_permanent and not (
                self.settings.meta_app_id and self.settings.meta_app_secret
            ):
                hint_lines.append(
                    "💡 Para que pueda auto-extenderlo hasta ~60 días por código, agrega "
                    "<code>META_APP_ID</code> y <code>META_APP_SECRET</code> en <code>.env</code> "
                    "(o usa un System User Token permanente de Meta Business Manager)."
                )
            msg = (
                f"{header}\n\n"
                f"• <b>Validez:</b> {'Válido ✅' if status.is_valid else 'Inválido/Vencido ❌'}\n"
                f"• <b>Vigencia:</b> {html.escape(days_text)}\n"
                + (
                    f"• <b>Detalle:</b> {html.escape(status.message)}\n"
                    if status.message
                    else ""
                )
                + ("\n" + "\n".join(hint_lines) if hint_lines else "")
            )
            sent_id = await self._send_tech_admin_message(
                msg,
                target_chat_id=target_chat_id,
            )
            if sent_id is not None:
                self.notified_meta_token_day = today_key
        return status

    async def check_google_oauth_health(
        self,
        *,
        notify_always: bool = False,
        target_chat_id: int | None = None,
    ) -> GoogleOAuthStatus:
        """Check Google OAuth user token validity/age and remind tech admin before 7-day Testing expiry."""
        status = await asyncio.to_thread(
            check_google_oauth_token_health,
            self.settings.google_application_credentials,
            self.settings.google_oauth_credentials,
            5.0,
        )
        self.last_google_oauth_status = status
        today_key = self._get_reference_now().strftime("%Y-%m-%d")

        if not status.enabled:
            if notify_always:
                await self._send_tech_admin_message(
                    "📁 <b>Google Drive Auth:</b> usando <code>Service Account</code> "
                    "(sin <code>GOOGLE_OAUTH_CREDENTIALS</code> configurado).",
                    target_chat_id=target_chat_id,
                )
            return status

        should_alert = (not status.is_valid) or status.needs_renewal or notify_always
        if should_alert and (notify_always or self.notified_google_oauth_day != today_key):
            if not status.is_valid:
                header = "🚨 <b>ALERTA: Token OAuth de Google Drive expirado/inválido</b>"
            elif status.needs_renewal:
                rem = status.days_until_7d_expiry if status.days_until_7d_expiry is not None else "?"
                header = f"⚠️ <b>RECORDATORIO: Renovar OAuth de Google Drive (quedan ~{rem} día(s) del límite de 7 días en modo Prueba)</b>"
            else:
                header = "📁 <b>Estado de Google Drive OAuth</b>"

            age_str = f"{status.age_days:.1f} días" if status.age_days is not None else "N/D"
            rem_str = (
                f"~{status.days_until_7d_expiry} día(s) (si la app sigue en modo Prueba)"
                if status.days_until_7d_expiry is not None
                else "N/D"
            )
            steps = (
                "\n\n<b>Pasos para renovar (2 minutos):</b>\n"
                "1. En tu PC ejecuta:\n"
                "   <code>.venv/bin/python scripts/google_oauth_setup.py</code>\n"
                "2. Abre la URL y autoriza con <code>ceo@nelhealthcoach.com</code>.\n"
                "3. Sube el archivo nuevo al servidor DigitalOcean:\n"
                "   <code>scp credentials/oauth_token.json root@TU_IP:/root/nhc-cm-agent/credentials/oauth_token.json</code>\n"
                "4. Reinicia el servicio en el servidor:\n"
                "   <code>ssh root@TU_IP \"systemctl restart nel-agent\"</code>"
            )
            msg = (
                f"{header}\n\n"
                f"• <b>Estado:</b> {'Válido ✅' if status.is_valid else 'Expirado/Inválido ❌'}\n"
                f"• <b>Antigüedad:</b> {html.escape(age_str)}\n"
                f"• <b>Vigencia estimada (Testing):</b> {html.escape(rem_str)}\n"
                f"• <b>Detalle:</b> {html.escape(status.message)}"
                f"{steps if (not status.is_valid or status.needs_renewal or notify_always) else ''}"
            )
            sent_id = await self._send_tech_admin_message(
                msg,
                target_chat_id=target_chat_id,
            )
            if sent_id is not None:
                self.notified_google_oauth_day = today_key
        return status

    async def cmd_id(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        chat = update.effective_chat
        if chat is None or update.effective_message is None:
            return
        allowed_ids = set(self.settings.telegram_admin_chat_ids) | set(
            self.settings.telegram_tech_admin_chat_ids
        )
        authorized = chat.id in allowed_ids
        if authorized:
            self._record_admin_profile_from_update(update)
        status_note = (
            "✅ Ya estás autorizado en este bot."
            if authorized
            else "ℹ️ Envía este número al administrador para agregarlo a <code>TELEGRAM_EXTRA_ADMIN_CHAT_IDS</code> en <code>.env</code>."
        )
        await update.effective_message.reply_text(
            f"🆔 Tu <b>Chat ID</b> directo con el bot es: <code>{chat.id}</code>\n{status_note}",
            parse_mode=ParseMode.HTML,
        )

    async def cmd_token(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return

        chat = update.effective_chat
        tech_ids = set(await self._resolve_tech_admin_chat_ids())
        user_profile = self._extract_profile_from_obj(getattr(update, "effective_user", None))
        is_tech_caller = bool(
            (chat is not None and chat.id in tech_ids)
            or self._profile_matches_tech_admin(user_profile)
        )
        if not is_tech_caller:
            await update.effective_message.reply_text(
                "🔐 Los recordatorios y renovaciones de OAuth y claves técnicas están configurados "
                "únicamente para Julio (@j_adamm28)."
            )
            return

        target_id = chat.id if chat is not None else None
        await update.effective_message.reply_text("🔐 Verificando estado de META_ACCESS_TOKEN y Google Drive OAuth...")
        try:
            await self.check_meta_token_health(notify_always=True, target_chat_id=target_id)
            await self.check_google_oauth_health(notify_always=True, target_chat_id=target_id)
        except Exception as exc:
            logger.exception("Error ejecutando /token: %s", exc)
            await self.notify_error(f"Error consultando estado de credenciales: {exc}")

    async def cmd_cancelar(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return

        scheduled_entries = await self._collect_scheduled_entries()
        pending_sessions = [
            s for s in self.pending_proposals.values() if s.status == "pending"
        ]

        if not scheduled_entries and not pending_sessions:
            await update.effective_message.reply_text(
                "ℹ️ No hay publicaciones programadas en cola ni propuestas esperando aprobación en este momento.\n\n"
                "Si deseas revisar o marcar como publicadas las pautas del documento mensual, usa /pautas.",
                parse_mode=ParseMode.HTML,
            )
            return

        lines = ["🛑 <b>Cancelar pautas pendientes por publicar</b>\n"]
        if scheduled_entries:
            lines.append(f"🕒 <b>Publicaciones programadas en cola ({len(scheduled_entries)}):</b>")
            for item in scheduled_entries[:15]:
                lines.append(
                    f"  • <code>{html.escape(str(item['label']))}</code> — {html.escape(str(item['when']))}"
                )
            if len(scheduled_entries) > 15:
                lines.append(f"  <i>... y {len(scheduled_entries) - 15} más</i>")
            lines.append("")

        if pending_sessions:
            lines.append(f"📝 <b>Propuestas esperando aprobación ({len(pending_sessions)}):</b>")
            for sess in pending_sessions[:15]:
                label = (
                    sess.existing_doc_header
                    or sess.doc_header
                    or str(sess.file_metadata.get("name", sess.proposal.short_title))
                )
                lines.append(f"  • <code>{html.escape(label)}</code>")
            if len(pending_sessions) > 15:
                lines.append(f"  <i>... y {len(pending_sessions) - 15} más</i>")
            lines.append("")

        lines.append(
            "<i>Nota: Las pautas canceladas ya no se publicarán automáticamente, pero las que ya estaban "
            "en el documento Pautas seguirán disponibles en /pautas por si luego deseas editarlas o reprogramarlas.</i>"
        )

        rows: list[list[InlineKeyboardButton]] = []
        if scheduled_entries:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🛑 Cancelar programadas ({len(scheduled_entries)})",
                        callback_data="cancel_all:scheduled",
                    )
                ]
            )
        if pending_sessions:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🗑️ Descartar propuestas pendientes ({len(pending_sessions)})",
                        callback_data="cancel_all:pending",
                    )
                ]
            )
        if scheduled_entries and pending_sessions:
            total_cnt = len(scheduled_entries) + len(pending_sessions)
            rows.append(
                [
                    InlineKeyboardButton(
                        f"💥 Cancelar TODO ({total_cnt})",
                        callback_data="cancel_all:both",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    "↩️ Mantener todo",
                    callback_data="cancel_all:abort",
                )
            ]
        )

        await update.effective_message.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )

    async def _handle_cancel_all_callback(
        self,
        update: Update,
        query: Any,
        scope: str,
    ) -> None:
        if scope == "abort":
            await query.edit_message_text(
                "↩️ Operación cancelada. Todas las pautas programadas y propuestas siguen activas.",
                reply_markup=None,
            )
            return

        if scope not in {"scheduled", "pending", "both"}:
            await query.edit_message_reply_markup(reply_markup=None)
            return

        actor = self._resolve_admin_actor_name(update)
        cancelled_scheduled = 0
        discarded_pending = 0

        if scope in {"scheduled", "both"}:
            scheduled_entries = await self._collect_scheduled_entries()
            for item in scheduled_entries:
                pid = str(item["proposal_id"])
                payload = item.get("payload")
                if await self._unschedule_session(pid, actor=actor, payload=payload):
                    cancelled_scheduled += 1

        if scope in {"pending", "both"}:
            pending_sessions = [
                s for s in list(self.pending_proposals.values()) if s.status == "pending"
            ]
            for sess in pending_sessions:
                await self._discard_pending_session(sess, actor=actor)
                discarded_pending += 1

        summary_parts: list[str] = []
        if scope in {"scheduled", "both"}:
            summary_parts.append(f"• Publicaciones programadas canceladas: <b>{cancelled_scheduled}</b>")
        if scope in {"pending", "both"}:
            summary_parts.append(f"• Propuestas pendientes descartadas: <b>{discarded_pending}</b>")

        await query.edit_message_text(
            f"🛑 <b>Cancelación masiva ejecutada por {html.escape(actor)}</b>\n\n"
            + "\n".join(summary_parts)
            + "\n\nYa no se publicará ninguna de las pautas canceladas. "
            "Usa /status para verificar la cola o /pautas si deseas editar/reprogramar alguna más adelante.",
            parse_mode=ParseMode.HTML,
            reply_markup=None,
        )
        logger.info(
            "Cancelación masiva (%s) ejecutada por %s: programadas=%d, propuestas=%d.",
            scope,
            actor,
            cancelled_scheduled,
            discarded_pending,
        )

    async def _collect_republicar_candidates(
        self,
        *,
        include_live_published: bool = False,
    ) -> list[dict[str, Any]]:
        """Collect overdue guidelines and published posts deleted/missing on Instagram."""
        now = self._get_reference_now()
        year_str = now.strftime("%Y")
        month_str = now.strftime("%m")
        creds = self.settings.google_application_credentials
        meta_token = await asyncio.to_thread(self._get_effective_meta_token)
        state = await asyncio.to_thread(load_state, self.settings.state_file_path)
        files_map: dict[str, Any] = state.get("files", {}) if isinstance(state.get("files"), dict) else {}
        media_posts: dict[str, Any] = state.get("media_posts", {}) if isinstance(state.get("media_posts"), dict) else {}

        media_id_by_file: dict[str, str] = {}
        for mid, mrec in media_posts.items():
            if isinstance(mrec, dict) and mrec.get("file_id"):
                media_id_by_file[str(mrec["file_id"])] = str(mid)

        recent_ig: list[dict[str, Any]] = []
        ig_fetch_ok = False
        try:
            recent_ig = await fetch_recent_instagram_media(
                ig_user_id=self.settings.ig_user_id,
                access_token=meta_token,
                limit=50,
            )
            ig_fetch_ok = True
        except Exception as exc:
            logger.debug("No se pudo consultar IG en /republicar: %s", exc)
        recent_ig_ids = {str(m.get("id", "")).strip() for m in recent_ig if m.get("id")}

        entries_by_header: dict[str, GuidelineEntry] = {}
        parsed_entries: list[GuidelineEntry] = []
        month_folder_id = ""
        month_files: list[dict[str, Any]] = []
        month_files_by_id: dict[str, dict[str, Any]] = {}
        guidelines_text = ""
        overdue_items: list[UnpublishedGuidelineItem] = []

        try:
            res = await asyncio.to_thread(
                ensure_current_month_folder,
                self.settings.drive_root_folder_id,
                year_str,
                month_str,
                creds,
                False,
            )
            if res.folder_id:
                month_folder_id = res.folder_id
                guidelines_text = await asyncio.to_thread(get_monthly_guidelines, month_folder_id, creds)
                month_files = await asyncio.to_thread(list_month_media_files, month_folder_id, creds)
                month_files_by_id = {str(f["id"]): f for f in month_files if f.get("id")}
                parsed_entries = parse_guidelines_entries(guidelines_text, default_tz=now.tzinfo)
                for entry in parsed_entries:
                    entries_by_header[_normalize_match_text(_strip_published_marker(entry.header))] = entry
                unpublished = await asyncio.to_thread(
                    find_unpublished_guidelines,
                    guidelines_text,
                    month_files,
                    self.settings.state_file_path,
                    recent_ig,
                    self._active_scheduler_file_ids(),
                    now,
                )
                overdue_items = [
                    it for it in unpublished if it.is_overdue and not it.has_active_job
                ]
        except Exception as exc:
            logger.debug("No se pudo cargar carpeta/Pautas actual en /republicar: %s", exc)

        candidates: list[dict[str, Any]] = []
        seen_file_ids: set[str] = set()

        # 1) Atrasadas del documento de Pautas
        for it in overdue_items:
            fid = str(it.drive_file["id"]) if it.drive_file else ""
            fname = str(it.drive_file.get("name", it.entry.header)) if it.drive_file else "Sin archivo en Drive"
            when = " ".join(p for p in (it.entry.fecha_raw, it.entry.horario_raw) if p) or "Sin fecha"
            if fid:
                seen_file_ids.add(fid)
            candidates.append(
                {
                    "kind": "overdue",
                    "badge": f"⏰ Atrasada ({when})",
                    "file_id": fid,
                    "name": fname,
                    "doc_header": it.entry.header,
                    "month_folder_id": month_folder_id,
                    "item": it,
                    "guidelines_text": guidelines_text,
                }
            )

        # 2) Publicadas en state.json que fueron borradas o no aparecen en IG
        published_entries: list[tuple[str, dict[str, Any]]] = []
        for fid, meta in files_map.items():
            if not isinstance(meta, dict):
                continue
            if str(meta.get("status", "")).upper() != "PUBLISHED":
                continue
            published_entries.append((str(fid), dict(meta)))

        published_entries.sort(
            key=lambda kv: str(kv[1].get("published_at") or kv[1].get("updated_at") or ""),
            reverse=True,
        )

        def _resolve_doc_entry(fid_val: str, fname_val: str, stored_header: str) -> GuidelineEntry | None:
            norm_h = _normalize_match_text(_strip_published_marker(stored_header))
            if norm_h and norm_h in entries_by_header:
                return entries_by_header[norm_h]
            target_file = month_files_by_id.get(fid_val) or {"id": fid_val, "name": fname_val}
            for cand_entry in parsed_entries:
                if _match_entry_to_drive_file(cand_entry, [target_file], files_map) is not None:
                    return cand_entry
            return None

        for fid, meta in published_entries:
            if fid in seen_file_ids:
                continue
            live_file = month_files_by_id.get(fid)
            fname = str(live_file.get("name") if live_file else meta.get("name") or fid)
            doc_header = str(meta.get("doc_header") or "")
            resolved_entry = _resolve_doc_entry(fid, fname, doc_header)
            if resolved_entry is not None:
                doc_header = _strip_published_marker(resolved_entry.header)
            ig_media_id = str(meta.get("media_id") or media_id_by_file.get(fid, "")).strip()

            is_live_on_ig: bool | None = None
            if ig_media_id:
                if ig_media_id in recent_ig_ids:
                    is_live_on_ig = True
                elif ig_fetch_ok:
                    is_live_on_ig = await check_instagram_media_exists(ig_media_id, meta_token)
            elif recent_ig and resolved_entry is not None:
                is_live_on_ig = _entry_matches_ig_post(resolved_entry, recent_ig)
            elif ig_fetch_ok:
                is_live_on_ig = False

            seen_file_ids.add(fid)
            if is_live_on_ig is True and not include_live_published:
                continue

            badge = (
                "✅ Activa en IG"
                if is_live_on_ig is True
                else "🗑️ Borrada / no encontrada en IG"
            )
            candidates.append(
                {
                    "kind": "published" if is_live_on_ig is True else "deleted",
                    "badge": badge,
                    "file_id": fid,
                    "name": fname,
                    "doc_header": doc_header,
                    "month_folder_id": str(meta.get("month_folder_id") or month_folder_id),
                }
            )

        # 3) Entradas marcadas [PUBLICADO] en el Doc Pautas cuyo archivo aún existe en Drive
        #    (cubre casos ya reabiertos parcialmente o marcados manualmente fuera de state.json)
        for entry in parsed_entries:
            if not entry.is_marked_published:
                continue
            drive_file = _match_entry_to_drive_file(entry, month_files, files_map)
            if drive_file is None:
                continue
            fid = str(drive_file["id"])
            if fid in seen_file_ids:
                continue
            fname = str(drive_file.get("name") or entry.header)
            meta = files_map.get(fid, {}) if isinstance(files_map.get(fid), dict) else {}
            ig_media_id = str(meta.get("media_id") or media_id_by_file.get(fid, "")).strip()

            is_live_on_ig: bool | None = None
            if ig_media_id:
                if ig_media_id in recent_ig_ids:
                    is_live_on_ig = True
                elif ig_fetch_ok:
                    is_live_on_ig = await check_instagram_media_exists(ig_media_id, meta_token)
            elif recent_ig:
                is_live_on_ig = _entry_matches_ig_post(entry, recent_ig)
            elif ig_fetch_ok:
                is_live_on_ig = False

            seen_file_ids.add(fid)
            if is_live_on_ig is True and not include_live_published:
                continue

            badge = (
                "✅ Activa en IG"
                if is_live_on_ig is True
                else "🗑️ Borrada / no encontrada en IG"
            )
            candidates.append(
                {
                    "kind": "published" if is_live_on_ig is True else "deleted",
                    "badge": badge,
                    "file_id": fid,
                    "name": fname,
                    "doc_header": _strip_published_marker(entry.header),
                    "month_folder_id": month_folder_id,
                }
            )

        return candidates

    async def _render_republicar_list(
        self,
        reply_target: Any,
        *,
        show_all_published: bool = False,
    ) -> None:
        candidates = await self._collect_republicar_candidates(
            include_live_published=show_all_published,
        )
        if not candidates:
            kb = (
                None
                if show_all_published
                else InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📦 Ver también ya publicadas en IG", callback_data="reopen_show_all:1")]]
                )
            )
            await reply_target.reply_text(
                "ℹ️ No hay publicaciones atrasadas ni borradas de Instagram pendientes por republicar.",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            return

        self.cached_reopen_candidates = {}
        title = (
            "🔄 <b>Republicar / Reprogramar (incluye publicadas en IG)</b>"
            if show_all_published
            else "🔄 <b>Republicar / Reprogramar (atrasadas y borradas en IG)</b>"
        )
        lines = [
            title,
            "Toca el nombre del archivo para verlo en Google Drive, o elige el botón para editar/reabrir:\n",
        ]
        rows: list[list[InlineKeyboardButton]] = []
        for idx, cand in enumerate(candidates[:12]):
            key = f"r{idx}"
            fid = str(cand.get("file_id") or "")
            fname = str(cand.get("name") or fid)
            doc_header = str(cand.get("doc_header") or "")
            label = doc_header or fname
            badge = str(cand.get("badge") or "")
            self.cached_reopen_candidates[key] = cand

            file_link = _drive_file_link_html(fid, fname)
            lines.append(f"• <b>{html.escape(label)}</b> [{html.escape(badge)}]\n  📁 {file_link}")
            btn_prefix = "⏰ Reprogramar:" if cand.get("kind") == "overdue" else "🔄 Reabrir:"
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{btn_prefix} {label[:44]}",
                        callback_data=f"reopen_pub:{key}",
                    )
                ]
            )

        if not show_all_published:
            rows.append(
                [
                    InlineKeyboardButton(
                        "📦 Ver también ya publicadas en IG",
                        callback_data="reopen_show_all:1",
                    )
                ]
            )

        await reply_target.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
            disable_web_page_preview=True,
        )

    async def cmd_republicar(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return
        await self._render_republicar_list(update.effective_message, show_all_published=False)

    async def _reopen_guideline_and_drive(
        self,
        *,
        month_folder_id: str,
        doc_header: str,
        file_id: str,
        file_name: str,
    ) -> str:
        """Clear [PUBLICADO] markers in state, Google Doc Pautas, and Drive appProperties."""
        if not month_folder_id:
            now = self._get_reference_now()
            res = await asyncio.to_thread(
                ensure_current_month_folder,
                self.settings.drive_root_folder_id,
                now.strftime("%Y"),
                now.strftime("%m"),
                self.settings.google_application_credentials,
                False,
            )
            month_folder_id = res.folder_id or ""

        if doc_header:
            await asyncio.to_thread(
                unmark_guideline_header_published,
                doc_header,
                self.settings.state_file_path,
            )
        if month_folder_id:
            try:
                unmark_res = (
                    await asyncio.to_thread(
                        unmark_entry_published_in_monthly_doc,
                        month_folder_id,
                        doc_header,
                        self.settings.google_application_credentials,
                    )
                    if doc_header
                    else "not_found"
                )
                if unmark_res == "not_found" and file_id:
                    # Header in state.json may be stale if Pautas header was renamed; match by Drive file.
                    g_text = await asyncio.to_thread(
                        get_monthly_guidelines,
                        month_folder_id,
                        self.settings.google_application_credentials,
                    )
                    m_files = await asyncio.to_thread(
                        list_month_media_files,
                        month_folder_id,
                        self.settings.google_application_credentials,
                    )
                    st_now = await asyncio.to_thread(load_state, self.settings.state_file_path)
                    rec_now = st_now.get("files", {}) if isinstance(st_now.get("files"), dict) else {}
                    target_f = next(
                        (f for f in m_files if str(f.get("id")) == file_id),
                        {"id": file_id, "name": file_name},
                    )
                    for cand_e in parse_guidelines_entries(g_text):
                        if _match_entry_to_drive_file(cand_e, [target_f], rec_now) is not None:
                            doc_header = _strip_published_marker(cand_e.header)
                            await asyncio.to_thread(
                                unmark_guideline_header_published,
                                doc_header,
                                self.settings.state_file_path,
                            )
                            await asyncio.to_thread(
                                unmark_entry_published_in_monthly_doc,
                                month_folder_id,
                                doc_header,
                                self.settings.google_application_credentials,
                            )
                            break
                if doc_header:
                    await asyncio.to_thread(
                        unmark_guideline_snapshot_published,
                        month_folder_id,
                        doc_header,
                        self.settings.state_file_path,
                    )
            except Exception as exc:
                logger.warning("No se pudo limpiar [PUBLICADO] del Doc para '%s': %s", doc_header, exc)

        if file_id:
            await asyncio.to_thread(
                clear_drive_file_published,
                file_id,
                self.settings.google_application_credentials,
            )
            new_status = "ALREADY_IN_GUIDELINES" if doc_header else "PENDING_APPROVAL"
            extra = (
                {"name": file_name, "matched_entry": doc_header}
                if doc_header
                else {"name": file_name, "month_folder_id": month_folder_id}
            )
            await asyncio.to_thread(
                mark_file_state,
                file_id,
                new_status,
                extra,
                self.settings.state_file_path,
            )
        return doc_header

    async def _handle_republish_callback(
        self,
        update: Update,
        query: Any,
        target_key: str,
    ) -> None:
        item = self.cached_reopen_candidates.get(target_key)
        if not item:
            await query.edit_message_text(
                "⚠️ La lista expiró. Ejecuta /republicar de nuevo.",
                reply_markup=None,
            )
            return

        if item.get("kind") == "overdue":
            overdue_obj = item.get("item")
            month_folder_id = str(item.get("month_folder_id") or "")
            guidelines_text = str(item.get("guidelines_text") or "")
            if isinstance(overdue_obj, UnpublishedGuidelineItem) and overdue_obj.drive_file is not None:
                session = self._build_session_from_guideline(
                    item=overdue_obj,
                    month_folder_id=month_folder_id,
                    guidelines_text=guidelines_text,
                )
                self.pending_proposals[session.proposal_id] = session
                chat_id = (
                    update.effective_chat.id
                    if update.effective_chat
                    else self.settings.telegram_admin_chat_id
                )
                self.awaiting_dm_edit_by_chat.pop(chat_id, None)
                self.awaiting_feedback_proposal_id = session.proposal_id
                self.awaiting_feedback_by_chat[chat_id] = session.proposal_id
                await self._send_session_card(
                    session,
                    header=f"⏰ Pauta atrasada lista para reprogramar ({overdue_obj.entry.header})",
                    ai_note="Escribe la nueva fecha/hora o cambios, o pulsa Aprobar si quieres publicarla ya.",
                    reply_markup=self._build_session_keyboard(session),
                )
                return
            await query.edit_message_text(
                f"⚠️ <b>{html.escape(str(item.get('doc_header') or 'Pauta'))}</b> está atrasada pero no tiene archivo vinculado en <code>Publicaciones</code> de Drive.",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
            return

        actor = self._resolve_admin_actor_name(update)
        fid = str(item["file_id"])
        fname = str(item["name"])
        doc_header = await self._reopen_guideline_and_drive(
            month_folder_id=str(item.get("month_folder_id") or ""),
            doc_header=str(item.get("doc_header") or ""),
            file_id=fid,
            file_name=fname,
        )
        await query.edit_message_text(
            f"✅ <b>Reabierta por {html.escape(actor)}:</b> {html.escape(doc_header or fname)} ({_drive_file_link_html(fid, fname)})\n\n"
            "• Ya quedó sin <code>[PUBLICADO]</code>; pulsa el botón de abajo para abrir <b>/pautas</b>, cambiar fecha/Meta Ads y programarla.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("📋 Abrir /pautas ahora", callback_data="pauta_list:open")]]
            ),
            disable_web_page_preview=True,
        )
        logger.info("Publicación '%s' (%s) reabierta para republicar por %s.", doc_header or fname, fid, actor)

    async def cmd_status(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if not self._is_authorized_admin(update):
            return

        pending = [s for s in self.pending_proposals.values() if s.status == "pending"]
        pending_ig = [s for s in self.pending_ig_interactions.values() if s.status == "pending"]
        scheduled_entries = await self._collect_scheduled_entries()

        tech_ids = set(await self._resolve_tech_admin_chat_ids())
        caller_chat = getattr(update, "effective_chat", None)
        caller_id = getattr(caller_chat, "id", None)
        is_tech_caller = isinstance(caller_id, int) and caller_id in tech_ids

        token_line = "• Meta Token: usa /token para verificar vencimiento"
        if self.last_meta_token_status is not None:
            st = self.last_meta_token_status
            if not st.is_valid:
                token_line = "• Meta Token: <b>❌ Inválido / Vencido</b> (usa /token)"
            elif st.is_permanent:
                token_line = "• Meta Token: <b>✅ Permanente (System User)</b>"
            elif st.days_remaining is not None:
                token_line = f"• Meta Token: <b>✅ Válido ({st.days_remaining} días restantes)</b>"

        lines = [
            "<b>📊 Estado del Agente y Cola</b>",
            f"• Propuestas esperando aprobación: <b>{len(pending)}</b>",
            f"• Comentarios/DMs pendientes en memoria: <b>{len(pending_ig)}</b>",
            f"• Publicaciones programadas en cola: <b>{len(scheduled_entries)}</b>",
        ]
        if is_tech_caller:
            lines.append(token_line)
        lines.extend([
            f"• Administradores configurados: <b>{len(self.settings.telegram_admin_chat_ids)} chat(s)</b>",
            f"• Meta Ads público guardado: <code>{html.escape(self.settings.meta_saved_audience_name)}</code>",
            (
                f"• TikTok (@nelhealthcoachoficial, Orgánico): <b>Configurado ({html.escape(self.settings.tiktok_publish_mode)})</b>"
                if self.settings.tiktok_enabled
                else "• TikTok (@nelhealthcoachoficial, Orgánico): <i>Sin credenciales TIKTOK_* en .env</i>"
            ),
        ])

        if scheduled_entries:
            lines.append("\n<b>🕒 Cola programada:</b>")
            for idx, item in enumerate(scheduled_entries, start=1):
                when = html.escape(str(item.get("when") or "Sin fecha"))
                label = html.escape(str(item.get("label") or item.get("proposal_id") or ""))
                fid = str(item.get("file_id") or "")
                fname = str(item.get("file_name") or "")
                mtype = str(item.get("media_type") or "")
                ads_tag = "Ads" if item.get("promote_in_ads") else "Orgánico"
                meta_tags = " · ".join(p for p in (mtype, ads_tag) if p)
                meta_suffix = f" [{html.escape(meta_tags)}]" if meta_tags else ""
                file_part = (
                    f"\n   📁 {_drive_file_link_html(fid, fname)}"
                    if fname
                    else ""
                )
                lines.append(
                    f"{idx}. <code>{when}</code> — <b>{label}</b>{meta_suffix}{file_part}"
                )
        else:
            lines.append("\n<i>No hay publicaciones programadas en cola actualmente.</i>")

        if pending:
            lines.append("\n<b>📝 Propuestas esperando aprobación:</b>")
            for sess in pending[:6]:
                pfid = str(sess.file_metadata.get("id", ""))
                pfname = str(sess.file_metadata.get("name", sess.proposal_id))
                ptitle = sess.proposal.short_title or pfname
                lines.append(
                    f"• <b>{html.escape(ptitle)}</b> — 📁 {_drive_file_link_html(pfid, pfname)}"
                )
            if len(pending) > 6:
                lines.append(f"• <i>… y {len(pending) - 6} más</i>")

        await update.effective_message.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


def register_handlers(application: Application, bot_controller: NelHealthCoachBot) -> None:
    """Attach command, callback, and text handlers to the Telegram Application."""
    bot_controller.application = application
    application.add_handler(CommandHandler(["start", "help"], bot_controller.cmd_start))
    application.add_handler(CommandHandler("check", bot_controller.cmd_check))
    application.add_handler(CommandHandler(["recursos", "pdfs", "guias"], bot_controller.cmd_recursos))
    application.add_handler(CommandHandler(["mensajes", "dms", "inbox"], bot_controller.cmd_mensajes))
    application.add_handler(CommandHandler(["pautas", "pendientes"], bot_controller.cmd_pautas))
    application.add_handler(CommandHandler(["republicar", "reabrir"], bot_controller.cmd_republicar))
    application.add_handler(CommandHandler(["cancelar", "cancel"], bot_controller.cmd_cancelar))
    application.add_handler(CommandHandler("calendario", bot_controller.cmd_calendario))
    application.add_handler(
        CommandHandler(["tendencias", "sugerencias", "suggest"], bot_controller.cmd_tendencias)
    )
    application.add_handler(CommandHandler("guion", bot_controller.cmd_guion))
    application.add_handler(CommandHandler(["metricas", "informe"], bot_controller.cmd_metricas))
    application.add_handler(CommandHandler(["captures", "tiktok_stats"], bot_controller.cmd_captures))
    application.add_handler(CommandHandler("token", bot_controller.cmd_token))
    application.add_handler(CommandHandler("id", bot_controller.cmd_id))
    application.add_handler(CommandHandler(["resumen", "pendientes_hoy"], bot_controller.cmd_resumen))
    application.add_handler(CommandHandler("status", bot_controller.cmd_status))
    application.add_handler(CallbackQueryHandler(bot_controller.handle_callback))
    application.add_handler(
        MessageHandler(
            (filters.VIDEO | filters.Document.VIDEO) & ~filters.COMMAND,
            bot_controller.handle_admin_video_submission,
        )
    )
    application.add_handler(
        MessageHandler(
            (filters.PHOTO | filters.Document.IMAGE) & ~filters.COMMAND,
            bot_controller.handle_admin_media_capture,
        )
    )
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, bot_controller.handle_admin_text)
    )
