"""Native FastAPI Instagram Webhook server for automated keyword DM & public replies."""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse

from config import Settings
from drive_service import (
    get_effective_meta_token,
    get_published_media,
    is_comment_processed,
    mark_comment_processed,
)
from meta_publisher import (
    GRAPH_API_BASE_URL,
    _extract_meta_error,
    _resolve_linked_page_credentials,
)

logger = logging.getLogger(__name__)
_INFLIGHT_COMMENT_IDS: set[str] = set()


def _strip_accents_upper(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text or "")
    no_marks = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return no_marks.upper()


def _keyword_matches(keyword: str, comment_text: str) -> bool:
    normalized_keyword = _strip_accents_upper(keyword.strip())
    if not normalized_keyword:
        return False

    normalized_text = _strip_accents_upper(comment_text)
    if re.fullmatch(r"[\w]+", normalized_keyword):
        pattern = rf"(?<!\w){re.escape(normalized_keyword)}(?!\w)"
        return re.search(pattern, normalized_text) is not None
    return normalized_keyword in normalized_text


def _render_dm_message(
    dm_message: str,
    keyword: str,
    target_link: str,
    username: str,
    website_url: str = "",
) -> str:
    """Build the final private DM text from custom `dm_message` with legacy `target_link` fallback."""
    clean_dm = dm_message.strip()
    clean_link = target_link.strip()
    clean_site = website_url.strip()
    mention = f"@{username.lstrip('@')}" if username.strip() else ""

    if clean_dm:
        rendered = clean_dm
        if "{username}" in rendered:
            rendered = rendered.replace("{username}", mention)
            rendered = re.sub(r"[ \t]+([!?,.:;])", r"\1", rendered)
            rendered = re.sub(r"[ \t]{2,}", " ", rendered).strip()
        if clean_link and clean_link not in rendered:
            rendered = f"{rendered}\n\n{clean_link}"
        if clean_site:
            domain_hint = re.sub(r"^https?://(?:www\.)?", "", clean_site.lower()).split("/", 1)[0].strip()
            if clean_site.lower() not in rendered.lower() and (not domain_hint or domain_hint not in rendered.lower()):
                rendered = (
                    f"{rendered}\n\n"
                    "✨ Te invito a visitar nuestra página web para descubrir cómo podemos acompañarte:\n"
                    f"{clean_site}"
                )
        return rendered

    effective_link = clean_link or clean_site
    if effective_link:
        greeting = f"¡Hola {mention}! 💚" if mention else "¡Hola! 💚"
        if clean_link and clean_site and clean_link != clean_site:
            return (
                f"{greeting} Gracias por comentar {keyword}.\n\n"
                f"Aquí tienes el enlace que solicitaste:\n{clean_link}\n\n"
                "✨ También te invito a visitar nuestra página web:\n"
                f"{clean_site}"
            )
        return (
            f"{greeting} Gracias por comentar {keyword}.\n\n"
            "✨ Te invito a visitar nuestra página web para conocer más:\n"
            f"{effective_link}"
        )
    return ""


async def _send_private_dm(
    client: httpx.AsyncClient,
    ig_user_id: str,
    access_token: str,
    comment_id: str,
    message_text: str,
) -> bool:
    endpoint = f"{GRAPH_API_BASE_URL}/{ig_user_id}/messages"
    payload = {
        "recipient": {"comment_id": comment_id},
        "message": {"text": message_text},
        "access_token": access_token,
    }
    response = await client.post(endpoint, json=payload)
    if response.is_error and response.status_code in {400, 404}:
        primary_status = response.status_code
        primary_error = _extract_meta_error(response)
        page_creds = await _resolve_linked_page_credentials(
            client, ig_user_id, access_token
        )
        if page_creds is not None:
            page_id, page_token = page_creds
            logger.info(
                "Private Reply en /%s/messages devolvió HTTP %d (%s); "
                "reintentando fallback via /%s/messages para comment_id=%s.",
                ig_user_id,
                primary_status,
                primary_error,
                page_id,
                comment_id,
            )
            response = await client.post(
                f"{GRAPH_API_BASE_URL}/{page_id}/messages",
                json={
                    "recipient": {"comment_id": comment_id},
                    "message": {"text": message_text},
                    "access_token": page_token,
                },
            )
    if response.is_error:
        logger.error(
            "Error enviando DM automático para comment_id=%s: %s",
            comment_id,
            _extract_meta_error(response),
        )
        return False

    logger.info("DM automático enviado con éxito para comment_id=%s.", comment_id)
    return True


async def _send_public_reply(
    client: httpx.AsyncClient,
    access_token: str,
    comment_id: str,
    reply_text: str,
) -> bool:
    endpoint = f"{GRAPH_API_BASE_URL}/{comment_id}/replies"
    response = await client.post(
        endpoint,
        data={
            "message": reply_text,
            "access_token": access_token,
        },
    )
    if response.is_error:
        logger.error(
            "Error respondiendo públicamente comment_id=%s: %s",
            comment_id,
            _extract_meta_error(response),
        )
        return False

    logger.info("Respuesta pública publicada para comment_id=%s.", comment_id)
    return True


async def _process_comment_event(
    settings: Settings,
    comment_id: str,
    media_id: str,
    comment_text: str,
    username: str,
    from_id: str = "",
    interaction_callback: Callable[..., Awaitable[None]] | None = None,
) -> None:
    if comment_id in _INFLIGHT_COMMENT_IDS:
        logger.info(
            "comment_id=%s ya está en procesamiento; se omite duplicado concurrente.",
            comment_id,
        )
        return
    _INFLIGHT_COMMENT_IDS.add(comment_id)
    dm_sent = False
    reply_sent = False
    try:
        already_processed = await asyncio.to_thread(
            is_comment_processed,
            comment_id,
            settings.state_file_path,
        )
        if already_processed:
            logger.info("comment_id=%s ya fue procesado; se omite duplicado.", comment_id)
            return

        active_token = await asyncio.to_thread(
            get_effective_meta_token,
            settings.meta_access_token,
            settings.state_file_path,
        )

        media_record = await asyncio.to_thread(
            get_published_media,
            media_id,
            settings.state_file_path,
        )
        keyword_matched = False
        if media_record and media_record.get("has_keyword_cta"):
            keyword = str(media_record.get("keyword", "")).strip().upper()
            keyword_matched = _keyword_matches(keyword, comment_text)

        if not keyword_matched:
            if interaction_callback is not None and comment_text.strip():
                await interaction_callback(
                    interaction_type="COMMENT",
                    event_id=comment_id,
                    sender_id=from_id,
                    sender_username=username,
                    message_text=comment_text,
                    media_id=media_id,
                )
            return

        keyword = str(media_record.get("keyword", "")).strip().upper()
        target_link = str(media_record.get("target_link", "")).strip()
        dm_message = str(media_record.get("dm_message", "")).strip()
        public_reply_text = str(media_record.get("public_reply_text", "")).strip()

        logger.info(
            "Palabra clave '%s' detectada en comment_id=%s (media_id=%s, user=@%s). Ejecutando respuesta desatendida.",
            keyword,
            comment_id,
            media_id,
            username or "desconocido",
        )

        dm_text = _render_dm_message(
            dm_message=dm_message,
            keyword=keyword,
            target_link=target_link,
            username=username,
            website_url=settings.website_url,
        )

        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
            if dm_text:
                dm_sent = await _send_private_dm(
                    client=client,
                    ig_user_id=settings.ig_user_id,
                    access_token=active_token,
                    comment_id=comment_id,
                    message_text=dm_text,
                )
            else:
                logger.warning(
                    "media_id=%s tiene keyword='%s' pero dm_message y target_link vacíos; se omite DM.",
                    media_id,
                    keyword,
                )

            if public_reply_text:
                reply_sent = await _send_public_reply(
                    client=client,
                    access_token=active_token,
                    comment_id=comment_id,
                    reply_text=public_reply_text,
                )
    except Exception as exc:
        logger.exception(
            "Error inesperado procesando comentario comment_id=%s (media_id=%s): %s",
            comment_id,
            media_id,
            exc,
        )
    finally:
        if dm_sent or reply_sent:
            try:
                await asyncio.to_thread(
                    mark_comment_processed,
                    comment_id=comment_id,
                    media_id=media_id,
                    username=username,
                    dm_sent=dm_sent,
                    reply_sent=reply_sent,
                    state_path=settings.state_file_path,
                )
            except Exception as mark_exc:
                logger.exception(
                    "No se pudo persistir mark_comment_processed para comment_id=%s: %s",
                    comment_id,
                    mark_exc,
                )
        _INFLIGHT_COMMENT_IDS.discard(comment_id)


async def _process_dm_event(
    settings: Settings,
    message_id: str,
    sender_id: str,
    message_text: str,
    interaction_callback: Callable[..., Awaitable[None]] | None = None,
) -> None:
    try:
        if interaction_callback is None or not message_text.strip():
            return
        already_processed = await asyncio.to_thread(
            is_comment_processed,
            message_id,
            settings.state_file_path,
        )
        if already_processed:
            logger.debug("DM mid=%s ya fue procesado; se omite duplicado.", message_id)
            return

        await interaction_callback(
            interaction_type="DM",
            event_id=message_id,
            sender_id=sender_id,
            sender_username="",
            message_text=message_text,
            media_id="",
        )
    except Exception as exc:
        logger.exception("Error inesperado procesando DM mid=%s: %s", message_id, exc)


def create_webhook_app(
    settings: Settings,
    interaction_callback: Callable[..., Awaitable[None]] | None = None,
) -> FastAPI:
    """Create the FastAPI application for Meta Instagram Webhook verification and events."""
    app = FastAPI(
        title="Nel Health Coach Instagram Webhook",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
    )

    @app.get("/health")
    async def health_check() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/webhook/instagram")
    async def verify_instagram_webhook(request: Request) -> PlainTextResponse:
        params = request.query_params
        mode = params.get("hub.mode")
        token = params.get("hub.verify_token")
        challenge = params.get("hub.challenge")

        if mode == "subscribe" and token == settings.webhook_verify_token and challenge is not None:
            logger.info("Webhook de Instagram verificado correctamente por Meta.")
            return PlainTextResponse(content=challenge, status_code=200)

        logger.warning(
            "Intento fallido de verificación de webhook (mode=%s).",
            mode,
        )
        raise HTTPException(status_code=403, detail="Webhook verification failed")

    @app.post("/webhook/instagram")
    async def handle_instagram_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> dict[str, str]:
        try:
            payload: dict[str, Any] = await request.json()
        except Exception as exc:
            logger.warning("Payload JSON inválido recibido en webhook: %s", exc)
            raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc

        entries = payload.get("entry")
        if not isinstance(entries, list):
            logger.info("Webhook IG recibido sin lista 'entry' válida; payload descartado.")
            return {"status": "ignored"}

        for entry in entries:
            if not isinstance(entry, dict):
                continue

            # 1. Comment events
            changes = entry.get("changes")
            if isinstance(changes, list):
                for change in changes:
                    if not isinstance(change, dict):
                        continue
                    field = str(change.get("field", "")).strip()
                    if field != "comments":
                        logger.info(
                            "Webhook IG evento changes/%s descartado (solo se procesa field='comments').",
                            field or "desconocido",
                        )
                        continue

                    value = change.get("value")
                    if not isinstance(value, dict):
                        logger.info(
                            "Webhook IG evento changes/comments descartado (sin objeto 'value')."
                        )
                        continue

                    comment_id = str(value.get("id", "")).strip()
                    comment_text = str(value.get("text", ""))
                    media_obj = value.get("media") if isinstance(value.get("media"), dict) else {}
                    media_id = str(media_obj.get("id", "")).strip()
                    from_obj = value.get("from") if isinstance(value.get("from"), dict) else {}
                    from_id = str(from_obj.get("id", "")).strip()
                    username = str(from_obj.get("username", "")).strip()

                    if not comment_id or not media_id:
                        logger.info(
                            "Webhook IG evento changes/comments descartado (faltan IDs: comment_id=%s, media_id=%s, sender_id=%s).",
                            comment_id or "N/A",
                            media_id or "N/A",
                            from_id or "N/A",
                        )
                        continue

                    if from_id and from_id == settings.ig_user_id:
                        logger.info(
                            "Webhook IG evento changes/comments descartado (comentario propio: comment_id=%s, sender_id=%s).",
                            comment_id,
                            from_id,
                        )
                        continue

                    logger.info(
                        "Webhook IG evento changes/comments encolado (comment_id=%s, media_id=%s, sender_id=%s, user=@%s).",
                        comment_id,
                        media_id,
                        from_id or "N/A",
                        username or "desconocido",
                    )
                    background_tasks.add_task(
                        _process_comment_event,
                        settings,
                        comment_id,
                        media_id,
                        comment_text,
                        username,
                        from_id,
                        interaction_callback,
                    )

            # 2. Direct Message events (`entry[].messaging[]` and `entry[].standby[]`)
            for dm_bucket_key in ("messaging", "standby"):
                dm_events = entry.get(dm_bucket_key)
                if not isinstance(dm_events, list):
                    continue
                for event in dm_events:
                    if not isinstance(event, dict):
                        continue
                    sender_obj = event.get("sender") if isinstance(event.get("sender"), dict) else {}
                    sender_id = str(sender_obj.get("id", "")).strip()
                    msg_obj = event.get("message")
                    if not isinstance(msg_obj, dict):
                        logger.info(
                            "Webhook IG evento %s descartado (sin objeto 'message', sender_id=%s).",
                            dm_bucket_key,
                            sender_id or "N/A",
                        )
                        continue
                    mid = str(msg_obj.get("mid", "")).strip()
                    if msg_obj.get("is_echo"):
                        logger.info(
                            "Webhook IG evento %s descartado (eco saliente is_echo=True, mid=%s, sender_id=%s).",
                            dm_bucket_key,
                            mid or "N/A",
                            sender_id or "N/A",
                        )
                        continue
                    msg_text = str(msg_obj.get("text", ""))
                    if not sender_id or not mid or not msg_text.strip():
                        logger.info(
                            "Webhook IG evento %s descartado (datos incompletos o sin texto, mid=%s, sender_id=%s).",
                            dm_bucket_key,
                            mid or "N/A",
                            sender_id or "N/A",
                        )
                        continue
                    if sender_id == settings.ig_user_id:
                        logger.info(
                            "Webhook IG evento %s descartado (mensaje propio, mid=%s, sender_id=%s).",
                            dm_bucket_key,
                            mid,
                            sender_id,
                        )
                        continue

                    logger.info(
                        "Webhook IG evento %s encolado (mid=%s, sender_id=%s).",
                        dm_bucket_key,
                        mid,
                        sender_id,
                    )
                    background_tasks.add_task(
                        _process_dm_event,
                        settings,
                        mid,
                        sender_id,
                        msg_text,
                        interaction_callback,
                    )

        return {"status": "ok"}

    return app
