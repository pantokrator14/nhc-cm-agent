"""Strict tests for Instagram Story detection/normalization and OAuth setup helper."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from google.auth.exceptions import RefreshError

import drive_service
import gemini_agent
from scripts import google_oauth_setup
from tests.test_bot_workflows import _make_bot


class TestStoryDetectionAndNormalization(unittest.TestCase):
    def test_is_story_filename_matches_explicit_story_names_and_avoids_false_positives(self) -> None:
        self.assertTrue(gemini_agent.is_story_filename("historia ORINAR.mp4"))
        self.assertTrue(gemini_agent.is_story_filename("historia SUEN\u0303O.mp4"))
        self.assertTrue(gemini_agent.is_story_filename("historia DISCIPLINA.mp4"))
        self.assertTrue(gemini_agent.is_story_filename("(HISTORIA) Desayuno.jpg"))
        self.assertTrue(gemini_agent.is_story_filename("12. Historia dormir.mp4"))
        self.assertTrue(gemini_agent.is_story_filename("story_ayuno.mp4"))

        self.assertFalse(gemini_agent.is_story_filename("14. orinar.mp4"))
        self.assertFalse(gemini_agent.is_story_filename("La historia del ayuno.mp4"))
        self.assertFalse(gemini_agent.is_story_filename("03. Protip Atención.mp4"))

    def test_normalize_proposal_forces_stories_even_with_presenter_on_camera(self) -> None:
        raw_proposal = gemini_agent.PostProposal(
            content_summary="Manuel hablando en formato historia sobre la hidratación.",
            has_presenter_on_camera=True,
            post_category="PRO_TIP",
            short_title="Historia Orinar",
            hook_title="Dato rápido del día",
            caption="Toma agua al despertar #salud #agua #bienestar",
            hashtags="#salud #agua #bienestar #habitos #nelhealthcoach",
            trend_alignment="Formato cercano tipo historia.",
            media_type="REELS",  # Simula el error reportado: Gemini propuso REELS
            scheduled_time="2026-11-24T10:00:00-04:00",
            schedule_reasoning="Mañana para historia.",
            promote_in_ads=True,
            ads_daily_budget_usd=5.0,
            ads_duration_days=5,
            ads_recommendation="Promocionar.",
            has_keyword_cta=False,
            keyword="",
            target_link="",
            public_reply_text="",
            publish_to_tiktok=True,
            tiktok_caption="Para TikTok",
        )
        file_meta = {
            "id": "file_hist_1",
            "name": "historia ORINAR.mp4",
            "mimeType": "video/mp4",
        }
        normalized = gemini_agent._normalize_proposal(
            raw_proposal,
            file_meta,
            datetime(2026, 11, 23, 19, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(normalized.media_type, "STORIES")
        self.assertEqual(normalized.post_category, "MAIN")
        self.assertEqual(normalized.short_title, "Orinar")
        self.assertFalse(normalized.promote_in_ads)
        self.assertEqual(normalized.ads_daily_budget_usd, 0.0)
        self.assertEqual(normalized.ads_duration_days, 0)
        self.assertFalse(normalized.publish_to_tiktok)
        self.assertEqual(normalized.tiktok_caption, "")
        self.assertEqual(normalized.hashtags, "")
        self.assertEqual(normalized.caption, "Toma agua al despertar")

    def test_compute_next_numbering_and_filename_for_story(self) -> None:
        mock_drive = MagicMock()
        mock_drive.files().list().execute.return_value = {
            "files": [
                {"id": "1", "name": "16. Meditar.mp4", "mimeType": "video/mp4"},
            ]
        }
        guidelines = "10. Meditar\nHistoria 1: Sueño\n"
        with patch.object(drive_service, "_get_drive_client", return_value=mock_drive):
            header, filename = drive_service.compute_next_numbering_and_filename(
                month_folder_id="month_1",
                guidelines_text=guidelines,
                post_category="MAIN",
                short_title="Gancho Inventado Por IA",
                original_filename="historia ORINAR.mp4",
                is_story=True,
            )
        self.assertEqual(header, "17. historia ORINAR")
        self.assertEqual(filename, "17. historia ORINAR.mp4")
        self.assertEqual(
            drive_service._match_entry_header("17. historia ORINAR"),
            ("MAIN", "historia ORINAR"),
        )


class TestStoryTelegramDisplayAndBuild(unittest.TestCase):
    def test_format_session_html_and_build_guideline_for_story(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            entry = drive_service.GuidelineEntry(
                header="Historia 1: Orinar",
                post_category="PRO_TIP",
                short_title="Orinar",
                fecha_raw="24/11/2026",
                horario_raw="10:00 a.m.",
                scheduled_dt=datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc),
                ads_raw="No.",
                promote_in_ads=False,
                ads_daily_budget_usd=0.0,
                ads_duration_days=0,
                hook_title="Escucha tu cuerpo",
                caption="Historia rápida.",
                hashtags="",
                has_keyword_cta=False,
                keyword="",
                target_link="",
                raw_block="",
            )
            item = drive_service.UnpublishedGuidelineItem(
                entry=entry,
                drive_file={"id": "h1", "name": "historia ORINAR.mp4", "mimeType": "video/mp4"},
                local_status="IN_DRIVE",
                is_overdue=False,
                has_active_job=False,
            )
            session = bot_ctrl._build_session_from_guideline(item, "month_1", "")
            self.assertEqual(session.proposal.media_type, "STORIES")
            self.assertFalse(session.proposal.publish_to_tiktok)

            card_html = bot_ctrl._format_session_html(session)
            self.assertIn("Historia IG (24h)", card_html)
            self.assertNotIn("Formato:", card_html)
            self.assertNotIn("TikTok (Orgánico)", card_html)
            self.assertNotIn("Gancho / Título", card_html)
            self.assertNotIn("Palabra clave (IG)", card_html)
            self.assertNotIn("Enlace DM", card_html)
            self.assertNotIn("Respuesta pública", card_html)
            self.assertNotIn("Mensaje DM automático", card_html)
            self.assertIn("Nota / Comentario opcional", card_html)
            self.assertNotIn("Caption sugerido", card_html)
            self.assertNotIn("Ubicación (IG)", card_html)

            # Non-story reel WITHOUT keyword CTA omits format, location, tiktok, hook, and all 4 CTA fields
            from telegram_bot import ProposalSession

            reel_no_cta = gemini_agent.PostProposal(
                content_summary="Reel sobre hidratación.",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="PRIMITIVOS",
                hook_title="Tu cuerpo no está enfermo.",
                caption="Cuida tu biología.\n\nRecuerda, tu comida, tu mejor medicina.",
                hashtags="#NelHealthCoach #Salud #Nutricion #Habitos #Energia",
                trend_alignment="Reel directo.",
                media_type="REELS",
                scheduled_time="2026-12-16T19:00:00-04:00",
                schedule_reasoning="Miércoles 16/12.",
                promote_in_ads=False,
                ads_daily_budget_usd=0.0,
                ads_duration_days=0,
                ads_recommendation="Orgánico.",
                has_keyword_cta=False,
                keyword="",
                target_link="",
                dm_message="",
                public_reply_text="",
                publish_to_tiktok=True,
                tiktok_caption="Para TikTok",
            )
            no_cta_card = bot_ctrl._format_session_html(
                ProposalSession(
                    proposal_id="p_no_cta",
                    month_folder_id="m1",
                    file_metadata={"id": "f1", "name": "11. PRIMITIVOS.mp4", "mimeType": "video/mp4"},
                    guidelines_text="=== PAUTAS ===",
                    proposal=reel_no_cta,
                )
            )
            for omitted in (
                "Formato:",
                "Ubicación (IG)",
                "TikTok (Orgánico)",
                "Gancho / Título",
                "Palabra clave (IG)",
                "Enlace DM",
                "Respuesta pública",
                "Mensaje DM automático",
            ):
                self.assertNotIn(omitted, no_cta_card)
            self.assertIn("Caption sugerido:", no_cta_card)

            # Non-story reel WITH keyword CTA shows ONLY proposed CTA fields while keeping omitted fields hidden
            reel_with_cta = reel_no_cta.model_copy(
                update={
                    "has_keyword_cta": True,
                    "keyword": "ORIGEN",
                    "target_link": "https://nelhealthcoach.com",
                    "public_reply_text": "¡Revisa tu DM!",
                    "dm_message": "Hola, te comparto los pasos.",
                }
            )
            cta_card = bot_ctrl._format_session_html(
                ProposalSession(
                    proposal_id="p_with_cta",
                    month_folder_id="m1",
                    file_metadata={"id": "f2", "name": "11. PRIMITIVOS.mp4", "mimeType": "video/mp4"},
                    guidelines_text="=== PAUTAS ===",
                    proposal=reel_with_cta,
                )
            )
            for omitted in ("Formato:", "Ubicación (IG)", "TikTok (Orgánico)", "Gancho / Título"):
                self.assertNotIn(omitted, cta_card)
            self.assertIn("Palabra clave (IG):", cta_card)
            self.assertIn("ORIGEN", cta_card)
            self.assertIn("Enlace DM:", cta_card)
            self.assertIn("Respuesta pública:", cta_card)
            self.assertIn("Mensaje DM automático:", cta_card)

            story_lines = drive_service.format_guideline_entry_lines(
                doc_header="Historia 1: Orinar",
                scheduled_dt=datetime(2026, 11, 24, 10, 0, tzinfo=timezone.utc),
                promote_in_ads=False,
                ads_recommendation="No aplica",
                hook_title="Escucha tu cuerpo",
                caption="Sticker de encuesta en pantalla",
                hashtags="",
                is_story=True,
            )
            self.assertFalse(any(l.startswith("Caption:") for l in story_lines))
            self.assertFalse(any(l.startswith("Hashtags:") for l in story_lines))
            self.assertIn("Nota / Comentario: Sticker de encuesta en pantalla", story_lines)

    def test_enforce_caption_and_hashtags_applies_closing_strips_cold_links_and_caps_5(self) -> None:
        raw_caption = (
            "¿Por qué tu metabolismo se siente lento aunque comas poco?\n\n"
            "Agenda tu cita en https://nelhealthcoach.com para empezar.\n\n"
            "Comenta METABOLISMO y guárdalo para compartirlo.\n"
            "#uno #dos #tres #cuatro #cinco #seis"
        )
        clean_cap, clean_tags = gemini_agent._enforce_caption_and_hashtags(
            raw_caption,
            "#salud #extra",
            max_count=5,
        )
        self.assertNotIn("https://", clean_cap)
        self.assertNotIn("Agenda tu cita", clean_cap)
        self.assertTrue(clean_cap.endswith(gemini_agent.MANDATORY_CAPTION_CLOSING))
        self.assertEqual(len(clean_tags.split()), 5)

        # Idempotent: does not duplicate closing when already present
        clean_cap2, _ = gemini_agent._enforce_caption_and_hashtags(
            clean_cap,
            clean_tags,
            max_count=5,
        )
        self.assertEqual(clean_cap2.count(gemini_agent.MANDATORY_CAPTION_CLOSING), 1)


class TestGoogleOAuthSetupHelper(unittest.TestCase):
    def test_load_client_credentials_and_extract_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "client.json"
            p.write_text(
                json.dumps(
                    {
                        "web": {
                            "client_id": "web-id.apps.googleusercontent.com",
                            "client_secret": "web-sec",
                        }
                    }
                ),
                encoding="utf-8",
            )
            cid, csec, kind = google_oauth_setup.load_client_credentials(p)
            self.assertEqual((cid, csec, kind), ("web-id.apps.googleusercontent.com", "web-sec", "web"))

        url = google_oauth_setup.build_authorization_url("cid123", "http://localhost:8765")
        self.assertIn("access_type=offline", url)
        self.assertIn("prompt=consent", url)
        self.assertIn("drive", url)
        self.assertIn("documents", url)

        code = google_oauth_setup.extract_code_from_input(
            "http://localhost:8765/?code=4/0AcvD&scope=https://www.googleapis.com/auth/drive"
        )
        self.assertEqual(code, "4/0AcvD")


class TestGoogleOAuthHealthReminder(unittest.IsolatedAsyncioTestCase):
    def test_check_google_oauth_token_health_warns_at_5_days_and_on_refresh_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            oauth_file = tmp / "oauth_token.json"
            old_ts = (datetime.now(timezone.utc) - timedelta(days=5, hours=12)).isoformat()
            oauth_file.write_text(
                json.dumps(
                    {
                        "type": "authorized_user",
                        "client_id": "cid",
                        "client_secret": "csec",
                        "refresh_token": "rtok",
                        "created_at": old_ts,
                    }
                ),
                encoding="utf-8",
            )
            mock_creds = MagicMock()
            with patch.dict(os.environ, {"GOOGLE_OAUTH_CREDENTIALS": str(oauth_file)}, clear=False), patch.object(
                drive_service.oauth2_credentials.Credentials,
                "from_authorized_user_file",
                return_value=mock_creds,
            ):
                status = drive_service.check_google_oauth_token_health(warn_age_days=5.0)
            self.assertTrue(status.enabled)
            self.assertTrue(status.is_valid)
            self.assertTrue(status.needs_renewal)
            self.assertEqual(status.days_until_7d_expiry, 1)

            # Simulate expired / revoked token
            mock_creds.refresh.side_effect = RefreshError("invalid_grant: Token has been expired or revoked.")
            with patch.dict(os.environ, {"GOOGLE_OAUTH_CREDENTIALS": str(oauth_file)}, clear=False), patch.object(
                drive_service.oauth2_credentials.Credentials,
                "from_authorized_user_file",
                return_value=mock_creds,
            ):
                bad_status = drive_service.check_google_oauth_token_health(warn_age_days=5.0)
            self.assertFalse(bad_status.is_valid)
            self.assertTrue(bad_status.needs_renewal)
            self.assertIn("invalid_grant", bad_status.message)

    async def test_bot_check_google_oauth_health_sends_developer_reminder_only_to_julio(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, mock_tg_bot = _make_bot(Path(tmpdir))
            # Add future third admin (Yisel) alongside Manuel and Julio
            bot_ctrl.settings = type(bot_ctrl.settings)(
                **{
                    **{
                        f: getattr(bot_ctrl.settings, f)
                        for f in bot_ctrl.settings.__dataclass_fields__
                    },
                    "telegram_extra_admin_chat_ids": (1002, 1003),
                }
            )
            mock_tg_bot.get_chat = AsyncMock(
                side_effect=lambda cid: {
                    1001: SimpleNamespace(id=1001, username="manuel_coach", full_name="Manuel Martínez"),
                    1002: SimpleNamespace(id=1002, username="j_adamm28", full_name="Julio José Adam Martínez"),
                    1003: SimpleNamespace(id=1003, username="yisel_team", full_name="Yisel"),
                }[cid]
            )
            warn_status = drive_service.GoogleOAuthStatus(
                enabled=True,
                is_valid=True,
                age_days=5.4,
                days_until_7d_expiry=1,
                needs_renewal=True,
                token_path="credentials/oauth_token.json",
                message="Token OAuth de Google activo y válido.",
            )
            with patch("telegram_bot.check_google_oauth_token_health", return_value=warn_status):
                await bot_ctrl.check_google_oauth_health()

            self.assertEqual(mock_tg_bot.send_message.call_count, 1)
            sent_call = mock_tg_bot.send_message.call_args_list[0].kwargs
            self.assertEqual(sent_call["chat_id"], 1002)
            text = sent_call["text"]
            self.assertIn("RECORDATORIO", text)
            self.assertIn("scripts/google_oauth_setup.py", text)
            self.assertIn("ceo@nelhealthcoach.com", text)
            self.assertIn("systemctl restart nel-agent", text)
            # Profile should be persisted in state.json so subsequent checks do not depend on get_chat
            profiles = drive_service.get_admin_profiles(bot_ctrl.settings.state_file_path)
            self.assertEqual(profiles["1002"]["username"], "j_adamm28")

    async def test_oauth_and_meta_key_reminders_never_leak_to_manuel_or_yisel(self) -> None:
        from meta_publisher import MetaTokenStatus

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            # 1001 = Manuel, 1002 = Julio (matched only by full_name without accents/case), 1003 = Yisel
            bot_ctrl.settings = type(bot_ctrl.settings)(
                **{
                    **{
                        f: getattr(bot_ctrl.settings, f)
                        for f in bot_ctrl.settings.__dataclass_fields__
                    },
                    "telegram_extra_admin_chat_ids": (1002, 1003),
                }
            )
            # Without any resolved profile or TELEGRAM_TECH_ADMIN_CHAT_IDS, alerts must NOT broadcast to Manuel/Yisel
            expiring_meta = MetaTokenStatus(
                is_valid=True,
                is_permanent=False,
                expires_at=int((datetime.now(timezone.utc) + timedelta(days=3)).timestamp()),
                days_remaining=3,
                refreshed=False,
                active_token="meta-tok",
                message="Token próximo a vencer",
            )
            with patch("telegram_bot.check_and_refresh_meta_token", AsyncMock(return_value=expiring_meta)):
                await bot_ctrl.check_meta_token_health()
            self.assertEqual(mock_tg_bot.send_message.call_count, 0)
            self.assertEqual(bot_ctrl.notified_meta_token_day, "")

            # Once Julio interacts with the bot (even without username, matching full_name), only Julio gets reminders
            julio_update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1002),
                effective_user=SimpleNamespace(id=1002, full_name="Julio Jose Adam Martinez"),
            )
            self.assertTrue(bot_ctrl._is_authorized_admin(julio_update))

            with patch("telegram_bot.check_and_refresh_meta_token", AsyncMock(return_value=expiring_meta)):
                await bot_ctrl.check_meta_token_health()
            self.assertEqual(mock_tg_bot.send_message.call_count, 1)
            self.assertEqual(mock_tg_bot.send_message.call_args_list[0].kwargs["chat_id"], 1002)
            self.assertIn("META_ACCESS_TOKEN vence en 3 día(s)", mock_tg_bot.send_message.call_args_list[0].kwargs["text"])

            # Runtime OAuth/token error via notify_error also goes ONLY to Julio; generic error goes to all 3 admins
            mock_tg_bot.send_message.reset_mock()
            await bot_ctrl.notify_error("DriveOAuthExpiredError: invalid_grant en oauth_token.json")
            self.assertEqual(mock_tg_bot.send_message.call_count, 1)
            self.assertEqual(mock_tg_bot.send_message.call_args_list[0].kwargs["chat_id"], 1002)

            mock_tg_bot.send_message.reset_mock()
            await bot_ctrl.notify_error("Error subiendo video MP4 a Instagram Graph API")
            self.assertEqual(mock_tg_bot.send_message.call_count, 3)

    async def test_cmd_token_and_daily_summary_hide_oauth_alerts_from_manuel_and_yisel(self) -> None:
        from drive_service import MonthFolderResolution
        from meta_publisher import MetaTokenStatus

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, mock_tg_bot = _make_bot(Path(tmpdir))
            bot_ctrl.settings = type(bot_ctrl.settings)(
                **{
                    **{
                        f: getattr(bot_ctrl.settings, f)
                        for f in bot_ctrl.settings.__dataclass_fields__
                    },
                    "telegram_extra_admin_chat_ids": (1002, 1003),
                    "telegram_tech_admin_chat_ids": (1002,),
                }
            )
            bot_ctrl.last_meta_token_status = MetaTokenStatus(
                is_valid=True,
                is_permanent=False,
                expires_at=int((datetime.now(timezone.utc) + timedelta(days=2)).timestamp()),
                days_remaining=2,
                refreshed=False,
                active_token="meta-tok",
                message="Por vencer",
            )
            bot_ctrl.last_google_oauth_status = drive_service.GoogleOAuthStatus(
                enabled=True,
                is_valid=True,
                age_days=6.0,
                days_until_7d_expiry=1,
                needs_renewal=True,
                token_path="credentials/oauth_token.json",
                message="Por vencer",
            )

            # Scheduled morning summary (notify_when_empty=False) with ONLY token alerts:
            # Julio (1002) receives it with Alertas técnicas; Manuel (1001) and Yisel (1003) receive NOTHING
            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m1", False)), patch(
                "telegram_bot.get_monthly_guidelines", return_value="=== PAUTAS DEL MES ==="
            ), patch("telegram_bot.list_month_media_files", return_value=[]), patch(
                "telegram_bot.fetch_recent_instagram_media", AsyncMock(return_value=[])
            ):
                sent = await bot_ctrl.send_daily_summary(
                    slot_label="Resumen de la mañana (08:30)",
                    notify_when_empty=False,
                )
            self.assertTrue(sent)
            self.assertEqual(mock_tg_bot.send_message.call_count, 1)
            self.assertEqual(mock_tg_bot.send_message.call_args_list[0].kwargs["chat_id"], 1002)
            self.assertIn("Alertas técnicas", mock_tg_bot.send_message.call_args_list[0].kwargs["text"])

            # Evening summary (notify_when_empty=True): Manuel & Yisel get "Todo al día" WITHOUT Alertas técnicas
            mock_tg_bot.send_message.reset_mock()
            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m1", False)), patch(
                "telegram_bot.get_monthly_guidelines", return_value="=== PAUTAS DEL MES ==="
            ), patch("telegram_bot.list_month_media_files", return_value=[]), patch(
                "telegram_bot.fetch_recent_instagram_media", AsyncMock(return_value=[])
            ):
                await bot_ctrl.send_daily_summary(
                    slot_label="Resumen de cierre (20:00)",
                    notify_when_empty=True,
                )
            self.assertEqual(mock_tg_bot.send_message.call_count, 3)
            by_chat = {c.kwargs["chat_id"]: c.kwargs["text"] for c in mock_tg_bot.send_message.call_args_list}
            self.assertIn("Alertas técnicas", by_chat[1002])
            self.assertNotIn("Alertas técnicas", by_chat[1001])
            self.assertIn("Todo al día", by_chat[1001])
            self.assertNotIn("Alertas técnicas", by_chat[1003])

            # /token called by Manuel (1001) declines politely without triggering alerts
            manuel_msg = MagicMock()
            manuel_msg.reply_text = AsyncMock()
            manuel_upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="manuel", full_name="Manuel Martínez"),
                effective_message=manuel_msg,
            )
            mock_tg_bot.send_message.reset_mock()
            await bot_ctrl.cmd_token(manuel_upd, SimpleNamespace())
            manuel_msg.reply_text.assert_awaited_once()
            self.assertIn("@j_adamm28", manuel_msg.reply_text.call_args.args[0])
            self.assertEqual(mock_tg_bot.send_message.call_count, 0)

            # /token called by Julio (1002) sends status ONLY to Julio
            julio_msg = MagicMock()
            julio_msg.reply_text = AsyncMock()
            julio_upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1002),
                effective_user=SimpleNamespace(id=1002, username="j_adamm28", full_name="Julio José Adam Martínez"),
                effective_message=julio_msg,
            )
            with patch(
                "telegram_bot.check_and_refresh_meta_token",
                AsyncMock(return_value=bot_ctrl.last_meta_token_status),
            ), patch(
                "telegram_bot.check_google_oauth_token_health",
                return_value=bot_ctrl.last_google_oauth_status,
            ):
                await bot_ctrl.cmd_token(julio_upd, SimpleNamespace())
            self.assertEqual(mock_tg_bot.send_message.call_count, 2)
            self.assertEqual(
                {c.kwargs["chat_id"] for c in mock_tg_bot.send_message.call_args_list},
                {1002},
            )


if __name__ == "__main__":
    unittest.main()
