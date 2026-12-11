"""Strict workflow tests for config loading, weekly metrics fallback delivery, and /guion resilience."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from apscheduler.schedulers.asyncio import AsyncIOScheduler

import config
from drive_service import DriveStorageQuotaError, MonthFolderResolution, get_performance_memory
from gemini_agent import VideoScriptResult, WeeklyMetricsReport
from telegram_bot import TELEGRAM_MAX_MESSAGE_LENGTH, NelHealthCoachBot


def _make_settings(tmp: Path, sa_path: Path) -> config.Settings:
    return config.Settings(
        gemini_api_key="gem-key",
        gemini_model="gemini-2.5-flash",
        google_application_credentials=sa_path,
        drive_root_folder_id="root_folder_1",
        telegram_bot_token="123:abc",
        telegram_admin_chat_id=1001,
        telegram_extra_admin_chat_ids=(1002,),
        meta_access_token="meta-tok",
        ig_user_id="ig-123",
        base_dir=tmp,
        state_file_path=tmp / "state.json",
    )


def _make_bot(tmp: Path) -> tuple[NelHealthCoachBot, MagicMock]:
    sa_path = tmp / "sa.json"
    sa_path.write_text(json.dumps({"type": "service_account", "client_email": "sa@test.iam"}), encoding="utf-8")
    settings = _make_settings(tmp, sa_path)
    scheduler = MagicMock(spec=AsyncIOScheduler)
    scheduler.get_jobs.return_value = []
    bot_ctrl = NelHealthCoachBot(settings=settings, scheduler=scheduler)

    mock_tg_bot = MagicMock()
    msg_counter = {"n": 0}

    async def _send_msg(**kwargs):
        msg_counter["n"] += 1
        return SimpleNamespace(message_id=msg_counter["n"])

    mock_tg_bot.send_message = AsyncMock(side_effect=_send_msg)
    mock_tg_bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=999))
    bot_ctrl.application = SimpleNamespace(bot=mock_tg_bot)
    return bot_ctrl, mock_tg_bot


class TestConfigValidation(unittest.TestCase):
    def test_load_settings_validates_oauth_path_and_impersonation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sa = tmp / "sa.json"
            sa.write_text("{}", encoding="utf-8")
            oauth = tmp / "oauth.json"
            oauth.write_text("{}", encoding="utf-8")
            env_file = tmp / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "GEMINI_API_KEY=k1",
                        f"GOOGLE_APPLICATION_CREDENTIALS={sa}",
                        f"GOOGLE_OAUTH_CREDENTIALS={oauth}",
                        "GOOGLE_DRIVE_IMPERSONATE_EMAIL=ceo@nelhealthcoach.com",
                        "DRIVE_ROOT_FOLDER_ID=root123",
                        "TELEGRAM_BOT_TOKEN=tg123",
                        "TELEGRAM_ADMIN_CHAT_ID=12345",
                        "META_ACCESS_TOKEN=meta123",
                        "IG_USER_ID=ig123",
                    ]
                ),
                encoding="utf-8",
            )
            clean_keys = {
                "GEMINI_API_KEY": "",
                "GOOGLE_APPLICATION_CREDENTIALS": "",
                "GOOGLE_OAUTH_CREDENTIALS": "",
                "GOOGLE_DRIVE_IMPERSONATE_EMAIL": "",
                "DRIVE_ROOT_FOLDER_ID": "",
                "TELEGRAM_BOT_TOKEN": "",
                "TELEGRAM_ADMIN_CHAT_ID": "",
                "META_ACCESS_TOKEN": "",
                "IG_USER_ID": "",
            }
            with patch.dict(os.environ, clean_keys, clear=False):
                for k in clean_keys:
                    os.environ.pop(k, None)
                settings = config.load_settings(env_file)
                self.assertEqual(settings.google_drive_impersonate_email, "ceo@nelhealthcoach.com")
                self.assertEqual(settings.google_oauth_credentials, oauth.resolve())

    def test_load_settings_rejects_missing_oauth_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sa = tmp / "sa.json"
            sa.write_text("{}", encoding="utf-8")
            env_file = tmp / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "GEMINI_API_KEY=k1",
                        f"GOOGLE_APPLICATION_CREDENTIALS={sa}",
                        f"GOOGLE_OAUTH_CREDENTIALS={tmp / 'does_not_exist.json'}",
                        "DRIVE_ROOT_FOLDER_ID=root123",
                        "TELEGRAM_BOT_TOKEN=tg123",
                        "TELEGRAM_ADMIN_CHAT_ID=12345",
                        "META_ACCESS_TOKEN=meta123",
                        "IG_USER_ID=ig123",
                    ]
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(config.ConfigurationError):
                    config.load_settings(env_file)

    def test_load_settings_parses_tech_admin_fields_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sa = tmp / "sa.json"
            sa.write_text("{}", encoding="utf-8")
            env_file = tmp / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "GEMINI_API_KEY=k1",
                        f"GOOGLE_APPLICATION_CREDENTIALS={sa}",
                        "DRIVE_ROOT_FOLDER_ID=root123",
                        "TELEGRAM_BOT_TOKEN=tg123",
                        "TELEGRAM_ADMIN_CHAT_ID=12345",
                        "TELEGRAM_TECH_ADMIN_CHAT_IDS=999, 888, 999",
                        "TELEGRAM_TECH_ADMIN_USERNAMES=@j_adamm28, OtroUser",
                        "TELEGRAM_TECH_ADMIN_NAMES=Julio José Adam Martínez",
                        "META_ACCESS_TOKEN=meta123",
                        "IG_USER_ID=ig123",
                    ]
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                settings = config.load_settings(env_file)
                self.assertEqual(settings.telegram_tech_admin_chat_ids, (999, 888))
                self.assertEqual(settings.telegram_tech_admin_usernames, ("j_adamm28", "otrouser"))
                self.assertEqual(settings.telegram_tech_admin_names, ("Julio José Adam Martínez",))


class TestWeeklyReportAndScriptWorkflows(unittest.IsolatedAsyncioTestCase):
    async def test_weekly_report_happy_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            ref_dt = datetime(2026, 11, 22, 20, 0, tzinfo=timezone.utc)
            fake_report = WeeklyMetricsReport(
                executive_summary="Crecimiento sólido del 15%.",
                report_document_text="Resumen Ejecutivo\nSubió el alcance.\nRecomendaciones:\nSeguir igual.",
                winning_insights="Reels matutinos con gancho directo tuvieron mejor retención.",
            )

            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m1", False)), patch(
                "telegram_bot.ensure_statistics_week_folder", return_value=("stats1", "week3_id", True)
            ), patch("telegram_bot.collect_previous_weekly_reports", return_value=[]), patch(
                "telegram_bot.get_monthly_guidelines", return_value="PAUTAS"
            ), patch(
                "telegram_bot.fetch_instagram_weekly_metrics", AsyncMock(return_value={"profile": {}, "posts": []})
            ), patch(
                "telegram_bot.fetch_meta_ads_weekly_insights", AsyncMock(return_value=[])
            ), patch(
                "telegram_bot.fetch_tiktok_recent_videos", AsyncMock(return_value=[])
            ), patch(
                "telegram_bot.generate_weekly_metrics_report", return_value=fake_report
            ), patch(
                "telegram_bot.create_or_update_google_doc", return_value=("doc_999", True)
            ):
                await bot_ctrl.generate_and_save_weekly_report(reference_dt=ref_dt)

            mem = get_performance_memory(tmp / "state.json")
            self.assertEqual(mem["winning_insights"], fake_report.winning_insights)
            self.assertEqual(mock_tg_bot.send_message.call_count, 2)
            sent_text = mock_tg_bot.send_message.call_args_list[0].kwargs["text"]
            self.assertIn("https://docs.google.com/document/d/doc_999/edit", sent_text)
            self.assertIn("https://drive.google.com/drive/folders/week3_id", sent_text)

    async def test_weekly_report_survives_storage_quota_error_and_sends_document(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            ref_dt = datetime(2026, 11, 22, 20, 0, tzinfo=timezone.utc)
            fake_report = WeeklyMetricsReport(
                executive_summary="Alcance semanal +20%.",
                report_document_text="INFORME SEMANA 3\nDetalle completo de métricas IG, Meta Ads y TikTok.",
                winning_insights="Los carruseles educativos lograron más guardados.",
            )

            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m1", False)), patch(
                "telegram_bot.ensure_statistics_week_folder", return_value=("stats1", "18__8pcfrbQDTSldqYTAX6MSjoosRy4aT", False)
            ), patch("telegram_bot.collect_previous_weekly_reports", return_value=[]), patch(
                "telegram_bot.get_monthly_guidelines", return_value="PAUTAS"
            ), patch(
                "telegram_bot.fetch_instagram_weekly_metrics", AsyncMock(return_value={"profile": {}, "posts": []})
            ), patch(
                "telegram_bot.fetch_meta_ads_weekly_insights", AsyncMock(return_value=[])
            ), patch(
                "telegram_bot.fetch_tiktok_recent_videos", AsyncMock(return_value=[])
            ), patch(
                "telegram_bot.generate_weekly_metrics_report", return_value=fake_report
            ), patch(
                "telegram_bot.create_or_update_google_doc",
                side_effect=DriveStorageQuotaError("Service Account sin cuota (403 storageQuotaExceeded)."),
            ):
                await bot_ctrl.generate_and_save_weekly_report(reference_dt=ref_dt)

            # Insights memory MUST still be saved
            mem = get_performance_memory(tmp / "state.json")
            self.assertEqual(mem["winning_insights"], fake_report.winning_insights)

            # Document attachment sent to both admins with full report bytes
            self.assertEqual(mock_tg_bot.send_document.call_count, 2)
            doc_bytes = mock_tg_bot.send_document.call_args_list[0].kwargs["document"].getvalue()
            self.assertEqual(doc_bytes.decode("utf-8"), fake_report.report_document_text)

            # Summary + folder link + quota explanation sent
            sent_text = mock_tg_bot.send_message.call_args_list[0].kwargs["text"]
            self.assertIn("sin guardar en Google Docs", sent_text)
            self.assertIn("18__8pcfrbQDTSldqYTAX6MSjoosRy4aT", sent_text)
            self.assertIn("Alcance semanal +20%.", sent_text)

    async def test_weekly_report_chunked_html_fallback_when_send_document_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            mock_tg_bot.send_document = AsyncMock(side_effect=RuntimeError("upload failed"))
            ref_dt = datetime(2026, 11, 22, 20, 0, tzinfo=timezone.utc)
            long_body = ("Línea de métrica importante <test & verify>\n" * 180).strip()
            fake_report = WeeklyMetricsReport(
                executive_summary="Resumen breve.",
                report_document_text=long_body,
                winning_insights="Insight clave.",
            )

            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m1", False)), patch(
                "telegram_bot.ensure_statistics_week_folder", return_value=("stats1", "week3_id", False)
            ), patch("telegram_bot.collect_previous_weekly_reports", return_value=[]), patch(
                "telegram_bot.get_monthly_guidelines", return_value="PAUTAS"
            ), patch(
                "telegram_bot.fetch_instagram_weekly_metrics", AsyncMock(return_value={"profile": {}, "posts": []})
            ), patch(
                "telegram_bot.fetch_meta_ads_weekly_insights", AsyncMock(return_value=[])
            ), patch(
                "telegram_bot.fetch_tiktok_recent_videos", AsyncMock(return_value=[])
            ), patch(
                "telegram_bot.generate_weekly_metrics_report", return_value=fake_report
            ), patch(
                "telegram_bot.create_or_update_google_doc",
                side_effect=DriveStorageQuotaError("storageQuotaExceeded"),
            ):
                await bot_ctrl.generate_and_save_weekly_report(reference_dt=ref_dt)

            admin_1001_msgs = [
                call.kwargs["text"]
                for call in mock_tg_bot.send_message.call_args_list
                if call.kwargs["chat_id"] == 1001
            ]
            self.assertGreaterEqual(len(admin_1001_msgs), 2)
            for msg in admin_1001_msgs:
                self.assertLessEqual(len(msg), TELEGRAM_MAX_MESSAGE_LENGTH)
                # Every <pre> tag must be properly balanced within each chunk
                self.assertEqual(len(re.findall(r"<pre>", msg)), len(re.findall(r"</pre>", msg)))

            combined = "\n".join(admin_1001_msgs)
            self.assertIn("Línea de métrica importante &lt;test &amp; verify&gt;", combined)

    async def test_generate_and_send_script_survives_drive_quota_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            fake_script = VideoScriptResult(
                title="Caminar después de comer",
                format_type="PRO_TIP",
                hook_0_3s="¿Sabías esto de caminar 10 minutos?",
                body_3_45s="Ayuda a regular la glucosa tras cada comida.",
                cta_45_60s="Guarda este video y compártelo.",
                recording_notes="Luz natural y plano medio.",
                caption="Camina 10 minutos después de comer.",
                hashtags="#salud #habitos #nelhealthcoach",
            )

            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m1", False)), patch(
                "telegram_bot.get_monthly_guidelines", return_value="PAUTAS"
            ), patch("telegram_bot.generate_video_script", return_value=fake_script), patch(
                "telegram_bot.append_or_create_scripts_doc",
                side_effect=DriveStorageQuotaError("Service Account sin cuota"),
            ):
                await bot_ctrl._generate_and_send_script("Caminar después de comer")

            sent_text = mock_tg_bot.send_message.call_args_list[0].kwargs["text"]
            self.assertIn("Caminar después de comer", sent_text)
            self.assertIn("¿Sabías esto de caminar 10 minutos?", sent_text)
            self.assertIn("No se pudo guardar automáticamente en Google Docs", sent_text)


class TestMetricsArgsAndDmPolling(unittest.IsolatedAsyncioTestCase):
    def test_resolve_metrics_reference_dt_supports_previous_and_specific_week(self) -> None:
        from drive_service import compute_month_week_info, resolve_metrics_reference_dt

        tz = timezone.utc
        tue_week4 = datetime(2026, 11, 24, 15, 0, tzinfo=tz)

        # `anterior` from week 4 (23-29 Nov) resolves to week 3 (16-22 Nov)
        prev_dt, prev_label = resolve_metrics_reference_dt(["anterior"], tue_week4)
        w_num, w_start, w_end = compute_month_week_info(prev_dt)
        self.assertEqual(w_num, 3)
        self.assertEqual((w_start.day, w_end.day), (16, 22))
        self.assertIn("Semana 3", prev_label)

        # `semana 3` or `3` resolves to week 3
        s3_dt, _ = resolve_metrics_reference_dt(["semana", "3"], tue_week4)
        self.assertEqual(compute_month_week_info(s3_dt)[0], 3)
        n3_dt, _ = resolve_metrics_reference_dt(["3"], tue_week4)
        self.assertEqual(compute_month_week_info(n3_dt)[0], 3)

        # Explicit date resolves to that week
        d_dt, _ = resolve_metrics_reference_dt(["2026-11-22"], tue_week4)
        self.assertEqual(compute_month_week_info(d_dt)[0], 3)

        # Invalid week raises ValueError
        with self.assertRaises(ValueError):
            resolve_metrics_reference_dt(["semana", "9"], tue_week4)

    async def test_cmd_metricas_accepts_previous_week_argument(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, _ = _make_bot(tmp)
            bot_ctrl._get_reference_now = MagicMock(
                return_value=datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
            )
            bot_ctrl.generate_and_save_weekly_report = AsyncMock()

            reply_msg = MagicMock()
            reply_msg.reply_text = AsyncMock()
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(first_name="Admin"),
                effective_message=reply_msg,
            )
            context = SimpleNamespace(args=["anterior"])

            await bot_ctrl.cmd_metricas(update, context)

            bot_ctrl.generate_and_save_weekly_report.assert_awaited_once()
            passed_dt = bot_ctrl.generate_and_save_weekly_report.call_args.kwargs["reference_dt"]
            self.assertEqual(passed_dt.day, 22)
            self.assertEqual(passed_dt.month, 11)
            self.assertIn("Semana 3", reply_msg.reply_text.call_args.args[0])

    async def test_cmd_mensajes_reports_meta_api_error_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, _ = _make_bot(tmp)
            reply_msg = MagicMock()
            reply_msg.reply_text = AsyncMock()
            update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(first_name="Admin"),
                effective_message=reply_msg,
            )
            context = SimpleNamespace(args=[])

            with patch(
                "telegram_bot.fetch_instagram_dm_messages_detailed",
                AsyncMock(return_value=([], 0, "Requires instagram_manage_messages (code=200)")),
            ):
                await bot_ctrl.cmd_mensajes(update, context)

            final_reply = reply_msg.reply_text.call_args_list[-1].args[0]
            self.assertIn("instagram_manage_messages", final_reply)

    async def test_fetch_dm_messages_resolves_linked_page_even_when_ig_endpoint_returns_empty(self) -> None:
        from meta_publisher import fetch_instagram_dm_messages_detailed

        def _fake_resp(status: int, payload: dict) -> MagicMock:
            resp = MagicMock()
            resp.status_code = status
            resp.is_error = status >= 400
            resp.json.return_value = payload
            resp.text = json.dumps(payload)
            return resp

        async def _mock_get(url: str, params: dict | None = None):
            if "/ig-123/conversations" in url or "/me/conversations" in url:
                return _fake_resp(200, {"data": []})
            if "/me/accounts" in url:
                return _fake_resp(
                    200,
                    {
                        "data": [
                            {
                                "id": "page-999",
                                "name": "Nel Health Coach",
                                "access_token": "page-tok",
                                "instagram_business_account": {"id": "ig-123"},
                            }
                        ]
                    },
                )
            if "/page-999/conversations" in url:
                return _fake_resp(
                    200,
                    {
                        "data": [
                            {
                                "id": "conv_req",
                                "participants": {"data": [{"id": "user-9", "username": "laura"}]},
                                "messages": {
                                    "data": [
                                        {
                                            "id": "mid_nontext",
                                            "created_time": (
                                                datetime.now(timezone.utc) - timedelta(hours=2)
                                            ).strftime("%Y-%m-%dT%H:%M:%S+0000"),
                                            "from": {"id": "user-9", "username": "laura"},
                                            "message": "",
                                        }
                                    ]
                                },
                            }
                        ]
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        mock_client = MagicMock()
        mock_client.get = AsyncMock(side_effect=_mock_get)
        mock_client_cm = MagicMock()
        mock_client_cm.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("meta_publisher.httpx.AsyncClient", return_value=mock_client_cm):
            msgs, threads_count, err = await fetch_instagram_dm_messages_detailed(
                ig_user_id="ig-123",
                access_token="user-tok",
                since_minutes=4320,
            )

        self.assertIsNone(err)
        self.assertEqual(threads_count, 1)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["sender_username"], "laura")
        self.assertIn("sin texto", msgs[0]["message_text"])

    async def test_manual_drive_check_notifies_when_no_new_files(self) -> None:
        import asyncio
        import main as main_mod
        from drive_service import MonthFolderResolution

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            scan_lock = asyncio.Lock()

            with patch("main.ensure_current_month_folder", return_value=MonthFolderResolution("m1", False)), patch(
                "main.get_monthly_doc_metadata", return_value={"id": "doc1"}
            ), patch("main.ensure_statistics_folder"), patch(
                "main.get_monthly_guidelines", return_value="PAUTAS"
            ), patch("main.list_pending_files", return_value=[]):
                await main_mod.run_monthly_drive_review(
                    bot_ctrl.settings, bot_ctrl, scan_lock, notify_always=True
                )

            sent_text = mock_tg_bot.send_message.call_args_list[0].kwargs["text"]
            self.assertIn("Escaneo completado", sent_text)
            self.assertIn("no hay archivos nuevos pendientes", sent_text)

    async def test_meta_token_health_clears_stale_state_and_uses_new_env_token(self) -> None:
        from drive_service import get_effective_meta_token, load_state, save_meta_auth_state
        from meta_publisher import MetaTokenStatus

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            state_path = tmp / "state.json"

            # Legacy stale state.json entry (old invalidated token without source_env_fp)
            save_meta_auth_state({"access_token": "old-revoked-tok", "expires_at": 0}, state_path)
            self.assertEqual(get_effective_meta_token("meta-tok", state_path), "old-revoked-tok")

            # First check fails on old token -> must clear state and retry with env token ("meta-tok")
            invalid_st = MetaTokenStatus(
                is_valid=False,
                is_permanent=False,
                expires_at=0,
                days_remaining=0,
                refreshed=False,
                active_token="old-revoked-tok",
                message="Invalid OAuth access token",
            )
            valid_st = MetaTokenStatus(
                is_valid=True,
                is_permanent=True,
                expires_at=0,
                days_remaining=None,
                refreshed=False,
                active_token="meta-tok",
                message="Token permanente activo",
            )

            with patch(
                "telegram_bot.check_and_refresh_meta_token",
                AsyncMock(side_effect=[invalid_st, valid_st]),
            ) as mock_check:
                res = await bot_ctrl.check_meta_token_health(notify_always=True)

            self.assertTrue(res.is_valid)
            self.assertEqual(mock_check.await_count, 2)
            self.assertEqual(mock_check.await_args_list[0].kwargs["access_token"], "old-revoked-tok")
            self.assertEqual(mock_check.await_args_list[1].kwargs["access_token"], "meta-tok")
            self.assertEqual(load_state(state_path)["meta_auth"], {})

            # When source_env_fp mismatches new .env token, get_effective_meta_token picks new env token immediately
            save_meta_auth_state(
                {
                    "access_token": "extended-old-tok",
                    "expires_at": 9999999999,
                    "source_env_fp": "different_fp_000",
                },
                state_path,
            )
            self.assertEqual(get_effective_meta_token("brand-new-env-tok", state_path), "brand-new-env-tok")

    def test_settings_defaults_to_venezuela_timezone_america_caracas(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            sa = tmp / "sa.json"
            sa.write_text("{}", encoding="utf-8")
            s = _make_settings(tmp, sa)
            self.assertEqual(s.timezone_name, "America/Caracas")
            now_ve = datetime.now(s.tzinfo)
            self.assertEqual(now_ve.utcoffset().total_seconds(), -4 * 3600)

            from drive_service import parse_guidelines_entries

            entries = parse_guidelines_entries(
                "=== PAUTAS DEL MES ===\n"
                "8. Orinar\n"
                "Fecha: Miércoles 25/11/2026\n"
                "Horario: 19:00 hrs\n"
                "Pauta en Meta Ads: Orgánico.\n"
                "Título / Gancho: Test\n"
                "Caption:\nHola\n"
                "Hashtags: #salud\n",
                default_tz=s.tzinfo,
            )
            self.assertEqual(len(entries), 1)
            self.assertIsNotNone(entries[0].scheduled_dt)
            self.assertEqual(entries[0].scheduled_dt.hour, 19)
            self.assertEqual(entries[0].scheduled_dt.utcoffset().total_seconds(), -4 * 3600)

    async def test_promote_instagram_post_includes_on_post_promoted_object_and_retries_clean_targeting(self) -> None:
        from meta_ads_service import promote_instagram_post

        def _resp(status: int, payload: dict) -> MagicMock:
            r = MagicMock()
            r.status_code = status
            r.is_error = status >= 400
            r.json.return_value = payload
            r.text = json.dumps(payload)
            return r

        adset_posts: list[dict] = []

        async def _mock_get(url: str, params: dict | None = None):
            if url.endswith("/act_111"):
                return _resp(200, {"id": "act_111", "account_status": 1, "funding_source": "card_1"})
            if "/boost_eligibility_info" in url or (params and params.get("fields") == "boost_eligibility_info"):
                return _resp(200, {"boost_eligibility_info": {"eligible_to_boost": True}})
            if url.endswith("/saved_audiences"):
                return _resp(
                    200,
                    {
                        "data": [
                            {
                                "id": "aud_1",
                                "name": "mujeres",
                                "targeting": {
                                    "geo_locations": {"countries": ["US"]},
                                    "genders": [2],
                                    "age_min": 25,
                                    "age_max": 54,
                                    "targeting_optimization": "expansion_all",
                                    "flexible_spec": [{"interests": [{"id": "123", "name": "Health"}]}],
                                },
                            }
                        ]
                    },
                )
            if url.endswith("/me/accounts"):
                return _resp(200, {"data": [{"id": "page_77", "instagram_business_account": {"id": "ig-123"}}]})
            raise AssertionError(f"Unexpected GET {url}")

        async def _mock_post(url: str, data: dict | None = None):
            if url.endswith("/campaigns"):
                return _resp(200, {"id": "camp_1"})
            if url.endswith("/adsets"):
                adset_posts.append(dict(data or {}))
                if len(adset_posts) == 1:
                    return _resp(
                        400,
                        {
                            "error": {
                                "message": "Invalid parameter",
                                "code": 100,
                                "error_subcode": 2490589,
                                "error_user_msg": "Targeting spec invalid",
                            }
                        },
                    )
                return _resp(200, {"id": "adset_1"})
            if url.endswith("/adcreatives"):
                return _resp(200, {"id": "creat_1"})
            if url.endswith("/ads"):
                return _resp(200, {"id": "ad_1"})
            raise AssertionError(f"Unexpected POST {url}")

        mock_client = MagicMock()
        mock_client.get = AsyncMock(side_effect=_mock_get)
        mock_client.post = AsyncMock(side_effect=_mock_post)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=mock_client)
        cm.__aexit__ = AsyncMock(return_value=False)

        with patch("meta_ads_service.httpx.AsyncClient", return_value=cm):
            res = await promote_instagram_post(
                access_token="tok",
                ig_user_id="ig-123",
                ad_account_id="act_111",
                ig_media_id="media_9",
                post_name="Orinar",
                daily_budget_usd=4.0,
                duration_days=5,
            )

        self.assertEqual(res.ad_id, "ad_1")
        self.assertEqual(len(adset_posts), 2)
        self.assertEqual(adset_posts[0]["destination_type"], "ON_POST")
        self.assertEqual(json.loads(adset_posts[0]["promoted_object"]), {"page_id": "page_77"})
        first_targeting = json.loads(adset_posts[0]["targeting"])
        self.assertNotIn("targeting_optimization", first_targeting)
        self.assertEqual(first_targeting["targeting_automation"], {"advantage_audience": 0})
        self.assertNotIn("explore", first_targeting.get("instagram_positions", []))
        retry_targeting = json.loads(adset_posts[1]["targeting"])
        self.assertNotIn("flexible_spec", retry_targeting)
        self.assertEqual(retry_targeting["genders"], [2])
        self.assertNotIn("explore", retry_targeting.get("instagram_positions", []))

    def test_sanitize_saved_targeting_strips_deprecated_explore_placements(self) -> None:
        from meta_ads_service import _default_fallback_targeting, _minimal_ig_targeting_from, _sanitize_saved_targeting

        sanitized = _sanitize_saved_targeting(
            {
                "geo_locations": {"countries": ["US"]},
                "instagram_positions": ["stream", "explore", "explore_home", "reels", "story"],
            }
        )
        self.assertEqual(sanitized["instagram_positions"], ["stream", "reels", "story"])
        self.assertNotIn("explore", _default_fallback_targeting()["instagram_positions"])
        self.assertEqual(
            _minimal_ig_targeting_from(sanitized)["instagram_positions"],
            ["stream", "reels", "story"],
        )
        self.assertNotIn(
            "instagram_positions",
            _minimal_ig_targeting_from(sanitized, include_positions=False),
        )

    async def test_fetch_dm_messages_resolves_linked_page_and_skips_answered_threads(self) -> None:
        from meta_publisher import fetch_instagram_dm_messages_with_status

        def _fake_resp(status: int, payload: dict) -> MagicMock:
            resp = MagicMock()
            resp.status_code = status
            resp.is_error = status >= 400
            resp.json.return_value = payload
            resp.text = json.dumps(payload)
            return resp

        async def _mock_get(url: str, params: dict | None = None):
            if "/ig-123/conversations" in url or "/me/conversations" in url:
                return _fake_resp(400, {"error": {"message": "Unsupported get request", "code": 100}})
            if "/me/accounts" in url:
                return _fake_resp(
                    200,
                    {
                        "data": [
                            {
                                "id": "page-999",
                                "name": "Nel Health Coach",
                                "access_token": "page-tok",
                                "instagram_business_account": {"id": "ig-123"},
                            }
                        ]
                    },
                )
            if "/page-999/conversations" in url:
                return _fake_resp(
                    200,
                    {
                        "data": [
                            {
                                "id": "conv_unanswered",
                                "participants": {"data": [{"id": "user-1", "username": "maria"}]},
                                "messages": {
                                    "data": [
                                        {
                                            "id": "mid_new",
                                            "created_time": (
                                                datetime.now(timezone.utc) - timedelta(hours=1)
                                            ).strftime("%Y-%m-%dT%H:%M:%S+0000"),
                                            "from": {"id": "user-1", "username": "maria"},
                                            "message": "Hola, ¿info del programa?",
                                        }
                                    ]
                                },
                            },
                            {
                                "id": "conv_answered",
                                "participants": {"data": [{"id": "user-2", "username": "ana"}]},
                                "messages": {
                                    "data": [
                                        {
                                            "id": "mid_own",
                                            "created_time": (
                                                datetime.now(timezone.utc) - timedelta(hours=2)
                                            ).strftime("%Y-%m-%dT%H:%M:%S+0000"),
                                            "from": {"id": "ig-123", "username": "nelhealthcoach"},
                                            "message": "¡Claro! Te escribo.",
                                        },
                                        {
                                            "id": "mid_old_user",
                                            "created_time": (
                                                datetime.now(timezone.utc) - timedelta(hours=3)
                                            ).strftime("%Y-%m-%dT%H:%M:%S+0000"),
                                            "from": {"id": "user-2", "username": "ana"},
                                            "message": "Pregunta ya respondida",
                                        },
                                    ]
                                },
                            },
                        ]
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        mock_client = MagicMock()
        mock_client.get = AsyncMock(side_effect=_mock_get)
        mock_client_cm = MagicMock()
        mock_client_cm.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("meta_publisher.httpx.AsyncClient", return_value=mock_client_cm):
            msgs, err = await fetch_instagram_dm_messages_with_status(
                ig_user_id="ig-123",
                access_token="user-tok",
                since_minutes=4320,
            )

        self.assertIsNone(err)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["event_id"], "mid_new")
        self.assertEqual(msgs[0]["sender_username"], "maria")


class TestScheduledPostEditAndUnschedule(unittest.IsolatedAsyncioTestCase):
    async def test_approved_card_can_be_edited_and_replaces_old_job_without_duplicates(self) -> None:
        from drive_service import load_scheduled_sessions, load_state
        from gemini_agent import PostProposal, RevisionResult
        from telegram_bot import ProposalSession

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            mock_tg_bot.edit_message_text = AsyncMock()
            mock_tg_bot.edit_message_reply_markup = AsyncMock()
            future_dt1 = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
            future_dt2 = (datetime.now(timezone.utc) + timedelta(days=4)).replace(microsecond=0)

            prop = PostProposal(
                content_summary="Video de prueba",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="Metabolismo activo",
                hook_title="Gancho inicial",
                caption="Texto corto.\n\nRecuerda, tu comida, tu mejor medicina.",
                hashtags="#Salud #Metabolismo #Habitos #Energia #NelHealthCoach",
                trend_alignment="Tendencia",
                media_type="REELS",
                scheduled_time=future_dt1.isoformat(),
                schedule_reasoning="Horario óptimo",
                promote_in_ads=False,
                ads_daily_budget_usd=0.0,
                ads_duration_days=0,
                ads_recommendation="Orgánico.",
                has_keyword_cta=True,
                keyword="ENERGIA",
                target_link="https://nelhealthcoach.com",
                dm_message="¡Hola! 💚\n\nhttps://nelhealthcoach.com",
                public_reply_text="¡Te escribí al DM! 💚",
                publish_to_tiktok=True,
                tiktok_caption="Texto TikTok",
            )
            sess = ProposalSession(
                proposal_id="sched_orig_1",
                month_folder_id="month_1",
                file_metadata={"id": "drive_file_1", "name": "video.mp4", "mimeType": "video/mp4"},
                guidelines_text="=== PAUTAS ===",
                proposal=prop,
                status="pending",
                admin_messages={1001: 500},
            )
            bot_ctrl.pending_proposals["sched_orig_1"] = sess

            query_approve = MagicMock()
            query_approve.data = "approve:sched_orig_1"
            query_approve.answer = AsyncMock()
            query_approve.edit_message_text = AsyncMock()
            query_approve.message = MagicMock()
            query_approve.message.reply_text = AsyncMock()
            upd_approve = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="julio", full_name="Julio"),
                callback_query=query_approve,
            )

            with patch.object(
                bot_ctrl,
                "_record_approval_in_drive_sync",
                return_value=("1. Metabolismo activo", "01. Metabolismo activo.mp4"),
            ):
                await bot_ctrl.handle_callback(upd_approve, SimpleNamespace())

            self.assertEqual(sess.status, "scheduled")
            self.assertIsNotNone(bot_ctrl.scheduler.get_job("publish_sched_orig_1"))
            self.assertIn("sched_orig_1", load_scheduled_sessions(bot_ctrl.settings.state_file_path))

            # Approved card keeps edit_scheduled and unschedule buttons
            edit_calls = [c for c in mock_tg_bot.edit_message_text.call_args_list if c.kwargs.get("reply_markup") is not None]
            self.assertTrue(edit_calls)
            approved_markup = edit_calls[-1].kwargs["reply_markup"]
            cb_list = [btn.callback_data for row in approved_markup.inline_keyboard for btn in row]
            self.assertIn("edit_scheduled:sched_orig_1", cb_list)
            self.assertIn("unschedule:sched_orig_1", cb_list)

            # Admin taps "✏️ Editar pauta programada"
            query_edit_sched = MagicMock()
            query_edit_sched.data = "edit_scheduled:sched_orig_1"
            query_edit_sched.answer = AsyncMock()
            query_edit_sched.edit_message_reply_markup = AsyncMock()
            query_edit_sched.message = MagicMock()
            query_edit_sched.message.reply_text = AsyncMock()
            upd_edit_sched = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="julio", full_name="Julio"),
                callback_query=query_edit_sched,
            )
            await bot_ctrl.handle_callback(upd_edit_sched, SimpleNamespace())

            new_pid = bot_ctrl.awaiting_feedback_by_chat.get(1001)
            self.assertIsNotNone(new_pid)
            self.assertNotEqual(new_pid, "sched_orig_1")

            # Admin requests changing date and activating Meta Ads
            revised_prop = prop.model_copy(
                update={
                    "scheduled_time": future_dt2.isoformat(),
                    "promote_in_ads": True,
                    "ads_daily_budget_usd": 5.0,
                    "ads_duration_days": 4,
                    "ads_recommendation": "SÍ ($5.00/día × 4 días)",
                }
            )
            rev_result = RevisionResult(
                ai_assessment="ACCEPTED",
                reasoning_message="Fecha movida y Meta Ads activado.",
                proposal=revised_prop,
            )
            msg_edit = MagicMock()
            msg_edit.text = "Muévelo al día 4 y activa Meta Ads de $5/día por 4 días"
            msg_edit.reply_text = AsyncMock()
            upd_text = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="julio", full_name="Julio"),
                effective_message=msg_edit,
            )
            with patch("telegram_bot.get_monthly_guidelines", return_value="=== PAUTAS ==="), patch(
                "telegram_bot.revise_post_proposal",
                return_value=rev_result,
            ):
                await bot_ctrl.handle_admin_text(upd_text, SimpleNamespace())

            # Approve the edited session -> must cancel old job and replace cleanly
            query_reapprove = MagicMock()
            query_reapprove.data = f"approve:{new_pid}"
            query_reapprove.answer = AsyncMock()
            query_reapprove.edit_message_text = AsyncMock()
            query_reapprove.message = MagicMock()
            query_reapprove.message.reply_text = AsyncMock()
            upd_reapprove = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="julio", full_name="Julio"),
                callback_query=query_reapprove,
            )
            with patch.object(
                bot_ctrl,
                "_record_approval_in_drive_sync",
                return_value=("1. Metabolismo activo", "01. Metabolismo activo.mp4"),
            ):
                await bot_ctrl.handle_callback(upd_reapprove, SimpleNamespace())

            self.assertEqual(sess.status, "cancelled")
            self.assertIsNone(bot_ctrl.scheduler.get_job("publish_sched_orig_1"))
            self.assertIsNotNone(bot_ctrl.scheduler.get_job(f"publish_{new_pid}"))
            saved = load_scheduled_sessions(bot_ctrl.settings.state_file_path)
            self.assertNotIn("sched_orig_1", saved)
            self.assertIn(new_pid, saved)
            self.assertTrue(saved[new_pid]["proposal"]["promote_in_ads"])

            # Now unschedule the new job via unschedule button
            query_unsched = MagicMock()
            query_unsched.data = f"unschedule:{new_pid}"
            query_unsched.answer = AsyncMock()
            query_unsched.edit_message_reply_markup = AsyncMock()
            query_unsched.edit_message_text = AsyncMock()
            upd_unsched = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="julio", full_name="Julio"),
                callback_query=query_unsched,
            )
            await bot_ctrl.handle_callback(upd_unsched, SimpleNamespace())

            self.assertEqual(bot_ctrl.pending_proposals[new_pid].status, "cancelled")
            self.assertIsNone(bot_ctrl.scheduler.get_job(f"publish_{new_pid}"))
            self.assertEqual(load_scheduled_sessions(bot_ctrl.settings.state_file_path), {})
            st = load_state(bot_ctrl.settings.state_file_path)
            self.assertEqual(st["files"]["drive_file_1"]["status"], "ALREADY_IN_GUIDELINES")

    async def test_pauta_unschedule_cancels_active_job_and_keeps_pauta_pending(self) -> None:
        from apscheduler.triggers.date import DateTrigger
        from drive_service import GuidelineEntry, UnpublishedGuidelineItem, load_scheduled_sessions, load_state, save_scheduled_session
        from gemini_agent import PostProposal
        from telegram_bot import ProposalSession

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            mock_tg_bot.edit_message_text = AsyncMock()
            mock_tg_bot.edit_message_reply_markup = AsyncMock()
            future_dt = (datetime.now(timezone.utc) + timedelta(days=3)).replace(microsecond=0)

            prop = PostProposal(
                content_summary="Resumen",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="Sueño",
                hook_title="Gancho",
                caption="Texto.\n\nRecuerda, tu comida, tu mejor medicina.",
                hashtags="#Sueno #Habitos #Salud #Energia #NelHealthCoach",
                trend_alignment="Trend",
                media_type="REELS",
                scheduled_time=future_dt.isoformat(),
                schedule_reasoning="Razón",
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
                tiktok_caption="TikTok",
            )
            sess = ProposalSession(
                proposal_id="job_pauta_1",
                month_folder_id="month_1",
                file_metadata={"id": "f_pauta_1", "name": "02. Sueno.mp4", "mimeType": "video/mp4"},
                guidelines_text="=== PAUTAS ===",
                proposal=prop,
                status="scheduled",
                doc_header="2. Sueño",
            )
            bot_ctrl.pending_proposals["job_pauta_1"] = sess
            save_scheduled_session("job_pauta_1", bot_ctrl._serialize_session(sess), bot_ctrl.settings.state_file_path)
            bot_ctrl.scheduler.add_job(
                bot_ctrl.execute_publication,
                trigger=DateTrigger(run_date=future_dt),
                args=["job_pauta_1"],
                id="publish_job_pauta_1",
            )

            entry = GuidelineEntry(
                header="2. Sueño",
                raw_block="",
                post_category="MAIN",
                short_title="Sueño",
                fecha_raw="05/12/2026",
                horario_raw="19:00",
                scheduled_dt=future_dt,
                promote_in_ads=False,
                ads_daily_budget_usd=0.0,
                ads_duration_days=0,
                ads_raw="Orgánico",
                hook_title="Gancho",
                caption="Texto",
                hashtags="#Sueno",
                has_keyword_cta=False,
                keyword="",
                target_link="",
                dm_message="",
                public_reply_text="",
                is_marked_published=False,
            )
            bot_ctrl.cached_unpublished_pautas["p0"] = UnpublishedGuidelineItem(
                entry=entry,
                drive_file={"id": "f_pauta_1", "name": "02. Sueno.mp4", "mimeType": "video/mp4"},
                local_status="APPROVED",
                is_overdue=False,
                has_active_job=True,
            )

            query = MagicMock()
            query.data = "pauta_unschedule:p0"
            query.answer = AsyncMock()
            upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="manuel", full_name="Manuel"),
                callback_query=query,
            )
            await bot_ctrl.handle_callback(upd, SimpleNamespace())

            self.assertIsNone(bot_ctrl.scheduler.get_job("publish_job_pauta_1"))
            self.assertEqual(load_scheduled_sessions(bot_ctrl.settings.state_file_path), {})
            self.assertEqual(load_state(bot_ctrl.settings.state_file_path)["files"]["f_pauta_1"]["status"], "ALREADY_IN_GUIDELINES")


class TestBulkCancelCommand(unittest.IsolatedAsyncioTestCase):
    async def test_cmd_cancelar_when_empty_reports_no_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            msg = MagicMock()
            msg.reply_text = AsyncMock()
            upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="manuel", full_name="Manuel"),
                effective_message=msg,
            )

            await bot_ctrl.cmd_cancelar(upd, SimpleNamespace())

            msg.reply_text.assert_awaited_once()
            text = msg.reply_text.call_args.args[0]
            self.assertIn("No hay publicaciones programadas", text)
            self.assertIsNone(msg.reply_text.call_args.kwargs.get("reply_markup"))

    async def test_cmd_cancelar_scheduled_only_and_both_scopes(self) -> None:
        from apscheduler.triggers.date import DateTrigger
        from drive_service import load_scheduled_sessions, load_state, save_scheduled_session
        from gemini_agent import PostProposal
        from telegram_bot import ProposalSession

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, mock_tg_bot = _make_bot(Path(tmpdir))
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            mock_tg_bot.edit_message_text = AsyncMock()
            future_dt = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)

            def _make_prop(title: str) -> PostProposal:
                return PostProposal(
                    content_summary="Resumen",
                    has_presenter_on_camera=True,
                    post_category="MAIN",
                    short_title=title,
                    hook_title="Gancho",
                    caption="Texto.\n\nRecuerda, tu comida, tu mejor medicina.",
                    hashtags="#Salud #Habitos #Energia #Sueno #NelHealthCoach",
                    trend_alignment="Trend",
                    media_type="REELS",
                    scheduled_time=future_dt.isoformat(),
                    schedule_reasoning="Razón",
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
                    tiktok_caption="TikTok",
                )

            sched_sess = ProposalSession(
                proposal_id="sched_1",
                month_folder_id="month_1",
                file_metadata={"id": "file_sched_1", "name": "01. Digestivo.mp4", "mimeType": "video/mp4"},
                guidelines_text="=== PAUTAS ===",
                proposal=_make_prop("Digestivo"),
                status="scheduled",
                doc_header="1. Digestivo",
                admin_messages={1001: 201},
            )
            pend_sess = ProposalSession(
                proposal_id="pend_1",
                month_folder_id="month_1",
                file_metadata={"id": "file_pend_1", "name": "nuevo.mp4", "mimeType": "video/mp4"},
                guidelines_text="=== PAUTAS ===",
                proposal=_make_prop("Nuevo video"),
                status="pending",
                admin_messages={1001: 202},
            )
            bot_ctrl.pending_proposals["sched_1"] = sched_sess
            bot_ctrl.pending_proposals["pend_1"] = pend_sess
            save_scheduled_session("sched_1", bot_ctrl._serialize_session(sched_sess), bot_ctrl.settings.state_file_path)
            bot_ctrl.scheduler.add_job(
                bot_ctrl.execute_publication,
                trigger=DateTrigger(run_date=future_dt),
                args=["sched_1"],
                id="publish_sched_1",
            )

            msg = MagicMock()
            msg.reply_text = AsyncMock()
            upd_cmd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="manuel", full_name="Manuel"),
                effective_message=msg,
            )
            await bot_ctrl.cmd_cancelar(upd_cmd, SimpleNamespace())

            markup = msg.reply_text.call_args.kwargs["reply_markup"]
            cb_data = [btn.callback_data for row in markup.inline_keyboard for btn in row]
            self.assertEqual(
                cb_data,
                ["cancel_all:scheduled", "cancel_all:pending", "cancel_all:both", "cancel_all:abort"],
            )

            # Cancel only scheduled first -> pending proposal remains intact
            query_sched = MagicMock()
            query_sched.data = "cancel_all:scheduled"
            query_sched.answer = AsyncMock()
            query_sched.edit_message_text = AsyncMock()
            upd_sched = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="manuel", full_name="Manuel"),
                callback_query=query_sched,
            )
            await bot_ctrl.handle_callback(upd_sched, SimpleNamespace())

            self.assertEqual(sched_sess.status, "cancelled")
            self.assertEqual(pend_sess.status, "pending")
            self.assertIsNone(bot_ctrl.scheduler.get_job("publish_sched_1"))
            self.assertEqual(load_scheduled_sessions(bot_ctrl.settings.state_file_path), {})
            self.assertEqual(
                load_state(bot_ctrl.settings.state_file_path)["files"]["file_sched_1"]["status"],
                "ALREADY_IN_GUIDELINES",
            )

            # Now cancel pending via cancel_all:both (with no scheduled left, still discards pending)
            query_both = MagicMock()
            query_both.data = "cancel_all:both"
            query_both.answer = AsyncMock()
            query_both.edit_message_text = AsyncMock()
            upd_both = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="manuel", full_name="Manuel"),
                callback_query=query_both,
            )
            await bot_ctrl.handle_callback(upd_both, SimpleNamespace())

            self.assertEqual(pend_sess.status, "discarded")
            self.assertEqual(
                load_state(bot_ctrl.settings.state_file_path)["files"]["file_pend_1"]["status"],
                "DISCARDED",
            )


class TestManualGuidelineSync(unittest.IsolatedAsyncioTestCase):
    async def test_manual_doc_edit_updates_scheduled_job_state_and_context(self) -> None:
        from apscheduler.triggers.date import DateTrigger
        from drive_service import (
            format_manual_guideline_changes_context,
            load_scheduled_sessions,
            load_state,
            save_scheduled_session,
        )
        from gemini_agent import PostProposal
        from telegram_bot import ProposalSession

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, mock_tg_bot = _make_bot(Path(tmpdir))
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            mock_tg_bot.edit_message_text = AsyncMock()
            tz = bot_ctrl.settings.tzinfo
            dt1 = (datetime.now(tz) + timedelta(days=2)).replace(hour=18, minute=0, second=0, microsecond=0)
            dt2 = (datetime.now(tz) + timedelta(days=4)).replace(hour=20, minute=30, second=0, microsecond=0)

            doc_v1 = (
                "=== PAUTAS DEL MES ===\n\n"
                "1. Digestivo activo\n"
                f"Fecha: {dt1.strftime('%d/%m/%Y')}\n"
                f"Horario: {dt1.strftime('%H:%M')}\n"
                "Pauta en Meta Ads: No (orgánico)\n"
                "Título / Gancho: Cuida tu digestión\n"
                "Caption: Texto inicial.\n"
                "Hashtags: #Salud #Digestion #Habitos #Energia #NelHealthCoach\n"
            )
            doc_v2 = (
                "=== PAUTAS DEL MES ===\n\n"
                "1. Digestivo activo\n"
                f"Fecha: {dt2.strftime('%d/%m/%Y')}\n"
                f"Horario: {dt2.strftime('%H:%M')}\n"
                "Pauta en Meta Ads: Sí ($6.00/día × 3 días)\n"
                "Título / Gancho: Cuida tu digestión\n"
                "Caption: Texto editado manualmente por Yisel.\n"
                "Hashtags: #Salud #Digestion #Habitos #Energia #NelHealthCoach\n"
            )

            prop = PostProposal(
                content_summary="Resumen",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="Digestivo activo",
                hook_title="Cuida tu digestión",
                caption="Texto inicial.",
                hashtags="#Salud #Digestion #Habitos #Energia #NelHealthCoach",
                trend_alignment="Trend",
                media_type="REELS",
                scheduled_time=dt1.isoformat(),
                schedule_reasoning="Razón",
                promote_in_ads=False,
                ads_daily_budget_usd=0.0,
                ads_duration_days=0,
                ads_recommendation="No (orgánico)",
                has_keyword_cta=False,
                keyword="",
                target_link="",
                dm_message="",
                public_reply_text="",
                publish_to_tiktok=True,
                tiktok_caption="Texto inicial.",
            )
            sess = ProposalSession(
                proposal_id="sched_manual_1",
                month_folder_id="month_1",
                file_metadata={"id": "fid_1", "name": "01. Digestivo activo.mp4", "mimeType": "video/mp4"},
                guidelines_text=doc_v1,
                proposal=prop,
                status="scheduled",
                doc_header="1. Digestivo activo",
                admin_messages={1001: 901},
            )
            bot_ctrl.pending_proposals["sched_manual_1"] = sess
            save_scheduled_session(
                "sched_manual_1",
                bot_ctrl._serialize_session(sess),
                bot_ctrl.settings.state_file_path,
            )
            bot_ctrl.scheduler.add_job(
                bot_ctrl.execute_publication,
                trigger=DateTrigger(run_date=dt1),
                args=["sched_manual_1"],
                id="publish_sched_manual_1",
            )

            # 1st run initializes snapshot quietly
            ev1 = await bot_ctrl.sync_manual_guideline_changes(
                month_folder_id="month_1",
                guidelines_text=doc_v1,
            )
            self.assertEqual(ev1, [])
            self.assertEqual(mock_tg_bot.send_message.await_count, 0)

            # 2nd run with identical doc -> no events
            ev2 = await bot_ctrl.sync_manual_guideline_changes(
                month_folder_id="month_1",
                guidelines_text=doc_v1 + "\n",
            )
            self.assertEqual(ev2, [])

            # 3rd run after Yisel manually edited the Google Doc
            ev3 = await bot_ctrl.sync_manual_guideline_changes(
                month_folder_id="month_1",
                guidelines_text=doc_v2,
            )
            self.assertEqual(len(ev3), 1)
            self.assertEqual(ev3[0]["change_type"], "modified")
            self.assertIn("Fecha", ev3[0]["changed_fields"])
            self.assertIn("Horario", ev3[0]["changed_fields"])
            self.assertIn("Meta Ads", ev3[0]["changed_fields"])
            self.assertIn("Caption", ev3[0]["changed_fields"])

            # ProposalSession, state.json, and APScheduler job are all updated
            self.assertEqual(sess.proposal.caption, "Texto editado manualmente por Yisel.")
            self.assertTrue(sess.proposal.promote_in_ads)
            self.assertAlmostEqual(sess.proposal.ads_daily_budget_usd, 6.0)
            self.assertEqual(sess.proposal.ads_duration_days, 3)
            self.assertEqual(
                datetime.fromisoformat(sess.proposal.scheduled_time),
                dt2,
            )
            saved = load_scheduled_sessions(bot_ctrl.settings.state_file_path)
            self.assertEqual(
                saved["sched_manual_1"]["proposal"]["caption"],
                "Texto editado manualmente por Yisel.",
            )
            st = load_state(bot_ctrl.settings.state_file_path)
            self.assertEqual(st["files"]["fid_1"]["status"], "APPROVED")
            self.assertEqual(st["files"]["fid_1"]["scheduled_time"], dt2.isoformat())

            # Notification sent to Telegram + context ready for following proposals
            self.assertGreaterEqual(mock_tg_bot.send_message.await_count, 1)
            notif_text = mock_tg_bot.send_message.call_args_list[-1].kwargs["text"]
            self.assertIn("Cambios manuales detectados", notif_text)
            self.assertIn("1. Digestivo activo", notif_text)

            ctx = format_manual_guideline_changes_context(
                month_folder_id="month_1",
                state_path=bot_ctrl.settings.state_file_path,
            )
            self.assertIn("Modificada manualmente: 1. Digestivo activo", ctx)
            self.assertIn("Caption", ctx)

            # 4th run: Yisel marks [PUBLICADO] directly in Doc -> cancels scheduled job
            doc_v3 = doc_v2.replace("1. Digestivo activo", "1. Digestivo activo [PUBLICADO]")
            ev4 = await bot_ctrl.sync_manual_guideline_changes(
                month_folder_id="month_1",
                guidelines_text=doc_v3,
            )
            self.assertEqual(len(ev4), 1)
            self.assertIn("Estado [PUBLICADO]", ev4[0]["changed_fields"])
            self.assertEqual(sess.status, "cancelled")
            self.assertIsNone(bot_ctrl.scheduler.get_job("publish_sched_manual_1"))
            self.assertEqual(load_scheduled_sessions(bot_ctrl.settings.state_file_path), {})
            self.assertEqual(
                load_state(bot_ctrl.settings.state_file_path)["files"]["fid_1"]["status"],
                "PUBLISHED",
            )

    async def test_bot_own_doc_write_does_not_trigger_manual_edit_alert(self) -> None:
        from drive_service import parse_guidelines_entries, upsert_guideline_entry_snapshot

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, mock_tg_bot = _make_bot(Path(tmpdir))
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            tz = bot_ctrl.settings.tzinfo
            dt1 = (datetime.now(tz) + timedelta(days=2)).replace(hour=18, minute=0, second=0, microsecond=0)

            doc_v1 = (
                "=== PAUTAS DEL MES ===\n\n"
                "1. Hidratación\n"
                f"Fecha: {dt1.strftime('%d/%m/%Y')}\n"
                f"Horario: {dt1.strftime('%H:%M')}\n"
                "Pauta en Meta Ads: No (orgánico)\n"
                "Título / Gancho: Bebe agua\n"
                "Caption: Toma agua.\n"
                "Hashtags: #Salud #Agua #Habitos #Energia #NelHealthCoach\n"
            )
            doc_v2 = doc_v1.replace("Toma agua.", "Toma agua todos los días.")

            # Baseline initialized
            await bot_ctrl.sync_manual_guideline_changes(
                month_folder_id="month_1",
                guidelines_text=doc_v1,
            )
            # Bot writes doc_v2 and updates snapshot directly
            written = parse_guidelines_entries(doc_v2, default_tz=tz)[0]
            upsert_guideline_entry_snapshot(
                "month_1",
                written,
                bot_ctrl.settings.state_file_path,
            )
            # Next poll sees doc_v2 -> must NOT alert as manual edit
            events = await bot_ctrl.sync_manual_guideline_changes(
                month_folder_id="month_1",
                guidelines_text=doc_v2,
            )
            self.assertEqual(events, [])
            self.assertEqual(mock_tg_bot.send_message.await_count, 0)


class TestMetaAdsDsaCommentPollingAndRepublish(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _resp(status: int, payload: dict) -> MagicMock:
        r = MagicMock()
        r.status_code = status
        r.is_error = status >= 400
        r.json.return_value = payload
        r.text = json.dumps(payload)
        return r

    async def test_promote_instagram_post_includes_dsa_fields_for_eu_targeting(self) -> None:
        from meta_ads_service import promote_instagram_post

        captured_adset_payloads: list[dict] = []

        async def _mock_get(url: str, params: dict | None = None, **kwargs):
            if url.endswith("/18123"):
                return self._resp(200, {"boost_eligibility_info": {"eligible_to_boost": True}})
            if url.endswith("/act_111"):
                return self._resp(
                    200,
                    {"id": "act_111", "account_status": 1, "funding_source_details": {"display_string": "Visa 1234"}},
                )
            if url.endswith("/act_111/saved_audiences"):
                return self._resp(
                    200,
                    {
                        "data": [
                            {
                                "id": "aud1",
                                "name": "mujeres",
                                "targeting": {
                                    "age_min": 25,
                                    "age_max": 65,
                                    "geo_locations": {"countries": ["US", "MX", "ES", "VE"]},
                                },
                            }
                        ]
                    },
                )
            if url.endswith("/me/accounts"):
                return self._resp(
                    200,
                    {"data": [{"id": "page_1", "name": "Nelhealthcoach", "instagram_business_account": {"id": "ig_1"}}]},
                )
            raise AssertionError(f"Unexpected GET: {url}")

        async def _mock_post(url: str, data: dict | None = None, **kwargs):
            if url.endswith("/act_111/campaigns"):
                return self._resp(200, {"id": "camp_1"})
            if url.endswith("/act_111/adsets"):
                captured_adset_payloads.append(dict(data or {}))
                return self._resp(200, {"id": "adset_1"})
            if url.endswith("/act_111/adcreatives"):
                return self._resp(200, {"id": "creat_1"})
            if url.endswith("/act_111/ads"):
                return self._resp(200, {"id": "ad_1"})
            raise AssertionError(f"Unexpected POST: {url}")

        mock_client = MagicMock()
        mock_client.get = AsyncMock(side_effect=_mock_get)
        mock_client.post = AsyncMock(side_effect=_mock_post)
        mock_client_cm = MagicMock()
        mock_client_cm.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client_cm.__aexit__ = AsyncMock(return_value=False)

        with patch("meta_ads_service.httpx.AsyncClient", return_value=mock_client_cm):
            res = await promote_instagram_post(
                access_token="tok",
                ig_user_id="ig_1",
                ad_account_id="111",
                ig_media_id="18123",
                post_name="Caminar",
                daily_budget_usd=4.0,
                duration_days=5,
                saved_audience_name="mujeres",
            )

        self.assertEqual(res.ad_id, "ad_1")
        self.assertEqual(captured_adset_payloads[0].get("dsa_beneficiary"), "Nelhealthcoach")
        self.assertEqual(captured_adset_payloads[0].get("dsa_payor"), "Nelhealthcoach")

    async def test_poll_instagram_comments_triggers_keyword_dm_and_skips_replied(self) -> None:
        from drive_service import is_comment_processed, save_published_media

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            save_published_media(
                media_id="media_libre",
                file_id="file_libre",
                has_keyword_cta=True,
                keyword="LIBRE",
                target_link="https://nelhealthcoach.com",
                dm_message="¡Hola! Te envío info.\n\nhttps://nelhealthcoach.com",
                public_reply_text="¡Te respondí al DM! 💪",
                state_path=bot_ctrl.settings.state_file_path,
            )

            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
            sent_dm_payloads: list[dict] = []
            sent_reply_payloads: list[dict] = []

            async def _mock_get(url: str, params: dict | None = None, **kwargs):
                if url.endswith("/comments"):
                    return self._resp(
                        200,
                        {
                            "data": [
                                {
                                    "id": "c_unanswered",
                                    "text": "Libre",
                                    "timestamp": now_iso,
                                    "from": {"id": "user_1", "username": "maryolaya76"},
                                    "username": "maryolaya76",
                                },
                                {
                                    "id": "c_already_replied",
                                    "text": "Libre 🙌",
                                    "timestamp": now_iso,
                                    "from": {"id": "user_2", "username": "yaneri14"},
                                    "username": "yaneri14",
                                    "replies": {
                                        "data": [
                                            {
                                                "id": "rep_1",
                                                "from": {"id": bot_ctrl.settings.ig_user_id, "username": "nelhealthcoach"},
                                            }
                                        ]
                                    },
                                },
                            ]
                        },
                    )
                raise AssertionError(f"Unexpected GET: {url}")

            async def _mock_post(url: str, json: dict | None = None, data: dict | None = None, **kwargs):
                if url.endswith("/messages"):
                    sent_dm_payloads.append(dict(json or {}))
                    return self._resp(200, {"message_id": "m_1"})
                if url.endswith("/replies"):
                    sent_reply_payloads.append(dict(data or {}))
                    return self._resp(200, {"id": "r_1"})
                raise AssertionError(f"Unexpected POST: {url}")

            mock_client = MagicMock()
            mock_client.get = AsyncMock(side_effect=_mock_get)
            mock_client.post = AsyncMock(side_effect=_mock_post)
            mock_client_cm = MagicMock()
            mock_client_cm.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client_cm.__aexit__ = AsyncMock(return_value=False)

            with patch("telegram_bot.fetch_recent_instagram_media", return_value=[]), patch(
                "meta_publisher.httpx.AsyncClient", return_value=mock_client_cm
            ), patch("instagram_webhook.httpx.AsyncClient", return_value=mock_client_cm):
                processed = await bot_ctrl.poll_instagram_comments()

            self.assertEqual(processed, 1)
            self.assertEqual(len(sent_dm_payloads), 1)
            self.assertEqual(sent_dm_payloads[0]["recipient"]["comment_id"], "c_unanswered")
            self.assertEqual(len(sent_reply_payloads), 1)
            self.assertTrue(is_comment_processed("c_unanswered", bot_ctrl.settings.state_file_path))
            self.assertFalse(is_comment_processed("c_already_replied", bot_ctrl.settings.state_file_path))

    async def test_cmd_republicar_reopens_published_post(self) -> None:
        from drive_service import load_state, mark_file_state, mark_guideline_header_published

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            mark_file_state(
                "fid_pub_1",
                "PUBLISHED",
                {
                    "name": "03. Caminar y quemar grasa.mp4",
                    "doc_header": "2. Caminar y quemar grasa",
                    "month_folder_id": "month_12",
                    "published_at": "2026-12-04T11:31:47+00:00",
                },
                bot_ctrl.settings.state_file_path,
            )
            mark_guideline_header_published(
                "2. Caminar y quemar grasa",
                "month_12",
                "fid_pub_1",
                bot_ctrl.settings.state_file_path,
            )

            msg = MagicMock()
            msg.reply_text = AsyncMock()
            upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="manuel", full_name="Manuel"),
                effective_message=msg,
            )
            await bot_ctrl.cmd_republicar(upd, SimpleNamespace())

            markup = msg.reply_text.call_args.kwargs["reply_markup"]
            cb = markup.inline_keyboard[0][0].callback_data
            self.assertTrue(cb.startswith("reopen_pub:"))

            query = MagicMock()
            query.data = cb
            query.answer = AsyncMock()
            query.edit_message_text = AsyncMock()
            upd_cb = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, username="manuel", full_name="Manuel"),
                callback_query=query,
            )
            with patch("telegram_bot.unmark_entry_published_in_monthly_doc", return_value="docs_api"), patch(
                "telegram_bot.clear_drive_file_published"
            ):
                await bot_ctrl.handle_callback(upd_cb, SimpleNamespace())

            st = load_state(bot_ctrl.settings.state_file_path)
            self.assertEqual(st["files"]["fid_pub_1"]["status"], "ALREADY_IN_GUIDELINES")
            self.assertEqual(st["published_guideline_headers"], {})


class TestTikTokCaptureWorkflow(unittest.IsolatedAsyncioTestCase):
    def test_state_tiktok_capture_append_move_and_clear(self) -> None:
        from drive_service import (
            append_tiktok_weekly_capture,
            clear_tiktok_weekly_captures,
            get_tiktok_weekly_snapshots,
            move_tiktok_weekly_capture,
            parse_tiktok_week_key,
            remove_tiktok_weekly_capture,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "state.json"
            bucket = append_tiktok_weekly_capture(
                "2026-12-W1",
                week_num=1,
                year=2026,
                month=12,
                period_label="Semana 1 (01/12 al 06/12)",
                capture_data={"capture_id": "cap111", "raw_summary": "1200 vistas"},
                state_path=state_path,
            )
            self.assertEqual(len(bucket["captures"]), 1)

            moved = move_tiktok_weekly_capture(
                "2026-12-W1",
                "cap111",
                target_week_key="2026-11-W4",
                week_num=4,
                year=2026,
                month=11,
                period_label="Semana 4 (23/11 al 29/11)",
                state_path=state_path,
            )
            self.assertTrue(moved)
            self.assertEqual(get_tiktok_weekly_snapshots("2026-12-W1", state_path), {})
            nov_bucket = get_tiktok_weekly_snapshots("2026-11-W4", state_path)
            self.assertEqual(len(nov_bucket["captures"]), 1)

            target_dt, label = parse_tiktok_week_key("2026-11-W4", tz=timezone.utc)
            self.assertEqual((target_dt.year, target_dt.month, target_dt.day), (2026, 11, 29))
            self.assertIn("Semana 4", label)

            self.assertTrue(remove_tiktok_weekly_capture("2026-11-W4", "cap111", state_path))
            self.assertEqual(get_tiktok_weekly_snapshots("2026-11-W4", state_path), {})

            append_tiktok_weekly_capture(
                "2026-12-W1",
                week_num=1,
                year=2026,
                month=12,
                period_label="Semana 1",
                capture_data={"capture_id": "cap222"},
                state_path=state_path,
            )
            self.assertEqual(clear_tiktok_weekly_captures("2026-12-W1", state_path), 1)

    async def test_handle_admin_media_capture_batches_album_dedups_and_rejects_non_analytics(self) -> None:
        from drive_service import get_tiktok_weekly_snapshots
        from gemini_agent import (
            TikTokCaptureAccountMetrics,
            TikTokCaptureExtraction,
            TikTokCaptureVideoMetric,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            bot_ctrl.capture_batch_delay_seconds = 0.02
            bot_ctrl._get_reference_now = MagicMock(
                return_value=datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
            )

            file_bytes_map = {
                "f_bad": bytearray(b"breakfast-photo"),
                "f_1": bytearray(b"tiktok-screenshot-1"),
                "f_2": bytearray(b"tiktok-screenshot-2"),
                "f_dup": bytearray(b"tiktok-screenshot-1"),
            }

            async def _fake_get_file(fid: str):
                f = MagicMock()
                f.download_as_bytearray = AsyncMock(return_value=file_bytes_map[fid])
                return f

            bot = MagicMock()
            bot.get_file = AsyncMock(side_effect=_fake_get_file)
            bot.send_message = AsyncMock()
            ctx = SimpleNamespace(bot=bot)

            # 1) Non-TikTok image should be rejected and not saved
            status_bad = MagicMock()
            status_bad.edit_text = AsyncMock()
            msg_bad = MagicMock()
            msg_bad.photo = [SimpleNamespace(file_id="f_bad")]
            msg_bad.document = None
            msg_bad.caption = ""
            msg_bad.media_group_id = None
            msg_bad.reply_text = AsyncMock(return_value=status_bad)
            upd_bad = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, first_name="Admin"),
                effective_message=msg_bad,
            )

            non_tt = TikTokCaptureExtraction(
                is_tiktok_analytics=False,
                raw_summary="Es una foto de desayuno.",
            )
            with patch("telegram_bot.extract_tiktok_stats_from_image", return_value=non_tt):
                await bot_ctrl.handle_admin_media_capture(upd_bad, ctx)
                await asyncio.sleep(0.08)

            self.assertIn("no parecen captures de estadísticas", status_bad.edit_text.call_args_list[-1].args[0])
            self.assertEqual(
                get_tiktok_weekly_snapshots("2026-12-W2", bot_ctrl.settings.state_file_path),
                {},
            )

            # 2) Album + duplicate photo sent together -> ONE consolidated summary message!
            valid_tt = TikTokCaptureExtraction(
                is_tiktok_analytics=True,
                screen_type="overview",
                period_detected="Últimos 7 días",
                account_metrics=TikTokCaptureAccountMetrics(views=5400, likes=320),
                videos=[TikTokCaptureVideoMetric(title="Agua con sal marina", views=2100, likes=140)],
                raw_summary="5,400 vistas totales y 320 me gusta en los últimos 7 días.",
            )

            status_batch = MagicMock()
            status_batch.edit_text = AsyncMock()

            def _make_photo_update(fid: str, caption: str = "", mg_id: str | None = "alb_99"):
                msg = MagicMock()
                msg.photo = [SimpleNamespace(file_id=fid)]
                msg.document = None
                msg.caption = caption
                msg.media_group_id = mg_id
                msg.reply_text = AsyncMock(return_value=status_batch)
                return SimpleNamespace(
                    effective_chat=SimpleNamespace(id=1001),
                    effective_user=SimpleNamespace(id=1001, first_name="Admin"),
                    effective_message=msg,
                ), msg

            upd_1, msg_1 = _make_photo_update("f_1", caption="semana pasada")
            upd_2, msg_2 = _make_photo_update("f_2", caption="")
            upd_dup, msg_dup = _make_photo_update("f_dup", caption="", mg_id="alb_100")

            with patch("telegram_bot.extract_tiktok_stats_from_image", return_value=valid_tt):
                await bot_ctrl.handle_admin_media_capture(upd_1, ctx)
                await bot_ctrl.handle_admin_media_capture(upd_2, ctx)
                await bot_ctrl.handle_admin_media_capture(upd_dup, ctx)
                # Only the first message in the batch creates a status message
                self.assertEqual(msg_1.reply_text.await_count, 1)
                self.assertEqual(msg_2.reply_text.await_count, 0)
                self.assertEqual(msg_dup.reply_text.await_count, 0)
                await asyncio.sleep(0.08)

            w1_bucket = get_tiktok_weekly_snapshots("2026-12-W1", bot_ctrl.settings.state_file_path)
            # 2 unique images saved, 1 duplicate skipped
            self.assertEqual(len(w1_bucket.get("captures", [])), 2)
            final_text = status_batch.edit_text.call_args_list[-1].args[0]
            self.assertIn("Nuevos guardados en este lote:</b> <b>2</b>", final_text)
            self.assertIn("duplicados omitidos", final_text)
            self.assertIn("Total acumulado en Semana 1:</b> <b>2</b> capture(s)", final_text)

    async def test_weekly_report_uses_saved_tiktok_captures_and_batch_move_callback(self) -> None:
        from drive_service import append_tiktok_weekly_captures_batch, get_tiktok_weekly_snapshots
        from gemini_agent import WeeklyMetricsReport

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, mock_tg_bot = _make_bot(Path(tmpdir))
            bot_ctrl._get_reference_now = MagicMock(return_value=datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc))

            _, added_ids, _ = append_tiktok_weekly_captures_batch(
                "2026-12-W2",
                week_num=2,
                year=2026,
                month=12,
                period_label="Semana 2 (07/12 al 13/12)",
                captures_data=[
                    {
                        "capture_id": "mvcap1",
                        "account_metrics": {"views": 8800, "likes": 510},
                        "raw_summary": "8,800 vistas orgánicas.",
                    },
                    {
                        "capture_id": "mvcap2",
                        "account_metrics": {"comments": 44},
                        "raw_summary": "44 comentarios.",
                    },
                ],
                state_path=bot_ctrl.settings.state_file_path,
            )
            bot_ctrl._capture_batch_ids["batch_ab"] = added_ids

            # Move entire batch from W2 to W1 via tt_mvb_prev callback
            query = MagicMock()
            query.data = "tt_mvb_prev:2026-12-W2:batch_ab"
            query.answer = AsyncMock()
            query.edit_message_text = AsyncMock()
            query.message = MagicMock()
            query.message.reply_text = AsyncMock()
            upd_mv = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, first_name="Admin"),
                callback_query=query,
            )
            await bot_ctrl.handle_callback(upd_mv, SimpleNamespace())
            self.assertEqual(get_tiktok_weekly_snapshots("2026-12-W2", bot_ctrl.settings.state_file_path), {})
            self.assertEqual(len(get_tiktok_weekly_snapshots("2026-12-W1", bot_ctrl.settings.state_file_path).get("captures", [])), 2)

            # Now generate report via tt_report callback for 2026-12-W1
            captured_args: dict[str, Any] = {}

            def _fake_report(*args, **kwargs):
                captured_args["args"] = args
                captured_args["kwargs"] = kwargs
                return WeeklyMetricsReport(
                    executive_summary="Resumen con TikTok.",
                    report_document_text="Resumen Ejecutivo\nTikTok: 8,800 vistas",
                    winning_insights="Ganchos de hidratación.",
                )

            query_rep = MagicMock()
            query_rep.data = "tt_report:2026-12-W1"
            query_rep.answer = AsyncMock()
            query_rep.message = MagicMock()
            query_rep.message.reply_text = AsyncMock()
            upd_rep = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, first_name="Admin"),
                callback_query=query_rep,
            )

            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m12", False)), patch(
                "telegram_bot.ensure_statistics_week_folder", return_value=("stats1", "w1_folder", False)
            ), patch("telegram_bot.collect_previous_weekly_reports", return_value=[]), patch(
                "telegram_bot.get_monthly_guidelines", return_value="PAUTAS"
            ), patch("telegram_bot.fetch_instagram_weekly_metrics", AsyncMock(return_value={})), patch(
                "telegram_bot.fetch_meta_ads_weekly_insights", AsyncMock(return_value=[])
            ), patch("telegram_bot.fetch_tiktok_recent_videos", AsyncMock(return_value=[])), patch(
                "telegram_bot.generate_weekly_metrics_report", side_effect=_fake_report
            ), patch("telegram_bot.create_or_update_google_doc", return_value=("doc_w1", False)):
                await bot_ctrl.handle_callback(upd_rep, SimpleNamespace())

            # Positional arg index 12 is tiktok_captures
            passed_captures = captured_args["args"][12]
            self.assertEqual(len(passed_captures), 2)
            self.assertEqual(passed_captures[0]["account_metrics"]["views"], 8800)

            admin_text = mock_tg_bot.send_message.call_args_list[-1].kwargs["text"]
            self.assertIn("actualizado", admin_text)
            self.assertIn("Captures de TikTok incluidos:</b> 2", admin_text)


class TestActorDisplayAndRequesterIdentification(unittest.IsolatedAsyncioTestCase):
    def test_resolve_admin_actor_name_prefers_full_name_over_username(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            upd_full = SimpleNamespace(
                effective_user=SimpleNamespace(
                    id=1001,
                    username="j_adamm28",
                    full_name="Julio José Adam Martínez",
                    first_name="Julio José",
                    last_name="Adam Martínez",
                )
            )
            self.assertEqual(
                bot_ctrl._resolve_admin_actor_name(upd_full),
                "Julio José Adam Martínez",
            )

            upd_parts = SimpleNamespace(
                effective_user=SimpleNamespace(
                    id=1002,
                    username="j_adamm28",
                    first_name="Julio",
                    last_name="Martínez",
                )
            )
            self.assertEqual(bot_ctrl._resolve_admin_actor_name(upd_parts), "Julio Martínez")

            upd_only_user = SimpleNamespace(
                effective_user=SimpleNamespace(id=1003, username="j_adamm28")
            )
            self.assertEqual(bot_ctrl._resolve_admin_actor_name(upd_only_user), "@j_adamm28")

    async def test_revision_passes_requester_name_to_gemini_prompt(self) -> None:
        from gemini_agent import PostProposal, RevisionResult, revise_post_proposal
        from telegram_bot import ProposalSession

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, mock_tg_bot = _make_bot(Path(tmpdir))
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            mock_tg_bot.edit_message_text = AsyncMock()
            future_dt = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
            prop = PostProposal(
                content_summary="Resumen",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="Biología",
                hook_title="Gancho",
                caption="Texto.\n\nRecuerda, tu comida, tu mejor medicina.",
                hashtags="#Salud #Habitos #Energia #Metabolismo #NelHealthCoach",
                trend_alignment="Trend",
                media_type="REELS",
                scheduled_time=future_dt.isoformat(),
                schedule_reasoning="Razón",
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
                tiktok_caption="Texto",
            )
            sess = ProposalSession(
                proposal_id="rev_julio_1",
                month_folder_id="month_1",
                file_metadata={"id": "f_1", "name": "PRIMITIVOS.mp4", "mimeType": "video/mp4"},
                guidelines_text="=== PAUTAS ===",
                proposal=prop,
                status="pending",
                admin_messages={1001: 601},
            )
            bot_ctrl.pending_proposals["rev_julio_1"] = sess
            bot_ctrl.awaiting_feedback_by_chat[1001] = "rev_julio_1"

            captured_prompt: dict[str, str] = {}

            def _fake_generate_content(**kwargs):
                captured_prompt["contents"] = kwargs.get("contents", "")
                cfg = kwargs.get("config")
                captured_prompt["sys"] = getattr(cfg, "system_instruction", "")
                return SimpleNamespace(
                    parsed=RevisionResult(
                        ai_assessment="ACCEPTED",
                        reasoning_message="Buena idea, Julio. Aplicado.",
                        proposal=prop,
                    ),
                    text="",
                )

            fake_client = MagicMock()
            fake_client.models.generate_content.side_effect = _fake_generate_content

            msg = MagicMock()
            msg.text = "Cámbialo a las 19:30"
            msg.reply_text = AsyncMock()
            upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(
                    id=1001,
                    username="j_adamm28",
                    full_name="Julio José Adam Martínez",
                ),
                effective_message=msg,
            )

            with patch("telegram_bot.get_monthly_guidelines", return_value="=== PAUTAS ==="), patch(
                "gemini_agent._resolve_client_and_model",
                return_value=(fake_client, "gemini-test"),
            ):
                await bot_ctrl.handle_admin_text(upd, SimpleNamespace())

            self.assertIn("Julio José Adam Martínez", captured_prompt["contents"])
            self.assertIn("dirígete a esta persona como 'Julio'", captured_prompt["contents"])
            self.assertIn("NUNCA asumas que el interlocutor es Manuel", captured_prompt["sys"])
            # Also ensure direct call without requester_name still works cleanly
            with patch(
                "gemini_agent._resolve_client_and_model",
                return_value=(fake_client, "gemini-test"),
            ):
                res = revise_post_proposal("PAUTAS", {"id": "1", "name": "a.mp4"}, prop, "ok")
                self.assertEqual(res.ai_assessment, "ACCEPTED")

    async def test_sync_manual_guideline_changes_handles_header_rename_without_unscheduling(self) -> None:
        from apscheduler.triggers.date import DateTrigger
        from drive_service import load_scheduled_sessions, save_scheduled_session
        from gemini_agent import PostProposal
        from telegram_bot import ProposalSession

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            tz = bot_ctrl.settings.tzinfo
            dt1 = (datetime.now(tz) + timedelta(days=2)).replace(hour=19, minute=30, second=0, microsecond=0)

            doc_v1 = (
                "=== PAUTAS DEL MES ===\n\n"
                "6. Biología primitiva en mundo moderno\n"
                f"Fecha: {dt1.strftime('%d/%m/%Y')}\n"
                f"Horario: {dt1.strftime('%H:%M')} hrs\n"
                "Pauta en Meta Ads: Orgánico.\n"
                "Título / Gancho: Tu cuerpo no está enfermo\n"
                "Caption:\nTexto único de prueba.\n"
                "Hashtags: #Salud #Habitos #Energia #Metabolismo #NelHealthCoach\n"
            )
            doc_v2 = doc_v1.replace("6. Biología primitiva en mundo moderno", "6. PRIMITIVOS")

            prop = PostProposal(
                content_summary="Resumen",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="Biología primitiva",
                hook_title="Tu cuerpo no está enfermo",
                caption="Texto único de prueba.",
                hashtags="#Salud #Habitos #Energia #Metabolismo #NelHealthCoach",
                trend_alignment="Trend",
                media_type="REELS",
                scheduled_time=dt1.isoformat(),
                schedule_reasoning="Razón",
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
                tiktok_caption="Texto",
            )
            sess = ProposalSession(
                proposal_id="sched_rename_1",
                month_folder_id="month_1",
                file_metadata={"id": "fid_prim", "name": "07. PRIMITIVOS.mp4", "mimeType": "video/mp4"},
                guidelines_text=doc_v1,
                proposal=prop,
                status="scheduled",
                doc_header="6. Biología primitiva en mundo moderno",
            )
            bot_ctrl.pending_proposals["sched_rename_1"] = sess
            save_scheduled_session("sched_rename_1", bot_ctrl._serialize_session(sess), bot_ctrl.settings.state_file_path)
            bot_ctrl.scheduler.add_job(
                bot_ctrl.execute_publication,
                trigger=DateTrigger(run_date=dt1),
                args=["sched_rename_1"],
                id="publish_sched_rename_1",
            )

            await bot_ctrl.sync_manual_guideline_changes(month_folder_id="month_1", guidelines_text=doc_v1)
            events = await bot_ctrl.sync_manual_guideline_changes(month_folder_id="month_1", guidelines_text=doc_v2)

            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["change_type"], "modified")
            self.assertIsNotNone(bot_ctrl.scheduler.get_job("publish_sched_rename_1"))
            self.assertEqual(sess.status, "scheduled")
            self.assertEqual(sess.doc_header, "6. PRIMITIVOS")
            saved = load_scheduled_sessions(bot_ctrl.settings.state_file_path)
            self.assertEqual(saved["sched_rename_1"]["doc_header"], "6. PRIMITIVOS")


class TestDailySummaryAndResumenCommand(unittest.IsolatedAsyncioTestCase):
    async def test_daily_summary_silent_when_empty_for_morning_noon_but_replies_at_evening_and_cmd(self) -> None:
        from drive_service import MonthFolderResolution

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, mock_tg_bot = _make_bot(Path(tmpdir))
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)

            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m1", False)), patch(
                "telegram_bot.get_monthly_guidelines", return_value="=== PAUTAS DEL MES ==="
            ), patch("telegram_bot.list_month_media_files", return_value=[]), patch(
                "telegram_bot.fetch_recent_instagram_media", AsyncMock(return_value=[])
            ):
                # 08:30 / 12:00 -> silent when no pending items
                sent_morning = await bot_ctrl.send_daily_summary(
                    slot_label="Resumen de la mañana (08:30)",
                    notify_when_empty=False,
                )
                self.assertFalse(sent_morning)
                mock_tg_bot.send_message.assert_not_awaited()

                # 20:00 -> sends "no hay pendientes"
                sent_evening = await bot_ctrl.send_daily_summary(
                    slot_label="Resumen de cierre (20:00)",
                    notify_when_empty=True,
                )
                self.assertTrue(sent_evening)
                evening_text = mock_tg_bot.send_message.call_args_list[-1].kwargs["text"]
                self.assertIn("no hay pendientes", evening_text)

                # /resumen command -> replies with "no hay pendientes"
                msg = MagicMock()
                msg.reply_text = AsyncMock()
                upd = SimpleNamespace(
                    effective_chat=SimpleNamespace(id=1001),
                    effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
                    effective_message=msg,
                )
                await bot_ctrl.cmd_resumen(upd, SimpleNamespace())
                self.assertGreaterEqual(msg.reply_text.await_count, 2)
                self.assertIn("no hay pendientes", msg.reply_text.call_args_list[-1].args[0])

    async def test_daily_summary_lists_pending_items_with_action_buttons_and_callbacks(self) -> None:
        from drive_service import MonthFolderResolution
        from gemini_agent import PostProposal
        from telegram_bot import IgInteractionSession, ProposalSession

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, mock_tg_bot = _make_bot(Path(tmpdir))
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            now = bot_ctrl._get_reference_now()
            overdue_dt = (now - timedelta(hours=4)).replace(microsecond=0)
            future_dt = (now + timedelta(days=2)).replace(microsecond=0)

            pautas_text = (
                "=== PAUTAS DEL MES ===\n\n"
                "4. FITONCIDAS\n"
                f"Fecha: {overdue_dt.strftime('%d/%m/%Y')}\n"
                f"Horario: {overdue_dt.strftime('%H:%M')} hrs\n"
                "Pauta en Meta Ads: Orgánico.\n"
                "Título / Gancho: Respira naturaleza\n"
                "Caption:\nTexto atrasado.\n"
                "Hashtags: #Salud #Habitos #Energia #Metabolismo #NelHealthCoach\n"
            )
            month_files = [
                {"id": "f_fit", "name": "05. FITONCIDAS.mp4", "mimeType": "video/mp4"},
            ]

            prop = PostProposal(
                content_summary="Resumen",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="Electrolitos",
                hook_title="Gancho",
                caption="Texto.\n\nRecuerda, tu comida, tu mejor medicina.",
                hashtags="#Salud #Habitos #Energia #Metabolismo #NelHealthCoach",
                trend_alignment="Trend",
                media_type="REELS",
                scheduled_time=future_dt.isoformat(),
                schedule_reasoning="Razón",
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
                tiktok_caption="Texto",
            )
            bot_ctrl.pending_proposals["prop_1"] = ProposalSession(
                proposal_id="prop_1",
                month_folder_id="m1",
                file_metadata={"id": "f_elec", "name": "MITO ELECTROLITOS.mp4", "mimeType": "video/mp4"},
                guidelines_text=pautas_text,
                proposal=prop,
                status="pending",
            )
            bot_ctrl.pending_ig_interactions["ig_1"] = IgInteractionSession(
                interaction_id="ig_1",
                event_id="dm_1",
                interaction_type="DM",
                sender_id="u_1",
                sender_label="@ana_salud",
                message_text="Hola Manuel, quiero información sobre el reto",
                suggested_replies=["¡Hola Ana!"],
                reasoning="Consulta sobre programa",
                status="pending",
            )

            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m1", False)), patch(
                "telegram_bot.get_monthly_guidelines", return_value=pautas_text
            ), patch("telegram_bot.list_month_media_files", return_value=month_files), patch(
                "telegram_bot.fetch_recent_instagram_media", AsyncMock(return_value=[])
            ):
                sent = await bot_ctrl.send_daily_summary(
                    slot_label="Resumen de la mañana (08:30)",
                    notify_when_empty=False,
                )

            self.assertTrue(sent)
            call_kwargs = mock_tg_bot.send_message.call_args_list[-1].kwargs
            summary_text = call_kwargs["text"]
            self.assertIn("Pautas atrasadas (1)", summary_text)
            self.assertIn("4. FITONCIDAS", summary_text)
            self.assertIn("Propuestas nuevas esperando aprobación (1)", summary_text)
            self.assertIn("MITO ELECTROLITOS.mp4", summary_text)
            self.assertIn("Comentarios / DMs IG sin responder (1)", summary_text)
            self.assertIn("@ana_salud", summary_text)
            self.assertIn("Paso a paso:", summary_text)

            markup = call_kwargs["reply_markup"]
            cb_data = [btn.callback_data for row in markup.inline_keyboard for btn in row]
            self.assertIn("summary_open:pautas", cb_data)
            self.assertIn("summary_open:proposals", cb_data)
            self.assertIn("summary_open:ig", cb_data)
            self.assertIn("summary_open:refresh", cb_data)

            # Verify callbacks resend pending cards cleanly
            query_prop = MagicMock()
            query_prop.data = "summary_open:proposals"
            query_prop.answer = AsyncMock()
            query_prop.message = MagicMock()
            query_prop.message.reply_text = AsyncMock()
            upd_prop = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
                callback_query=query_prop,
            )
            await bot_ctrl.handle_callback(upd_prop, SimpleNamespace())
            self.assertIn("MITO ELECTROLITOS.mp4", mock_tg_bot.send_message.call_args_list[-1].kwargs["text"])

            query_ig = MagicMock()
            query_ig.data = "summary_open:ig"
            query_ig.answer = AsyncMock()
            query_ig.message = MagicMock()
            query_ig.message.reply_text = AsyncMock()
            upd_ig = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
                callback_query=query_ig,
            )
            await bot_ctrl.handle_callback(upd_ig, SimpleNamespace())
            self.assertIn("@ana_salud", mock_tg_bot.send_message.call_args_list[-1].kwargs["text"])


class TestTelegramVideoSubmissionAndSmartRepublicar(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_caption_kept_exact_and_no_keyword_invented(self) -> None:
        from gemini_agent import PostProposal, _normalize_proposal

        now = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)
        exact_cap = "Salir a caminar cada mañana cambia tu energía."
        raw = PostProposal(
            content_summary="Video caminando",
            has_presenter_on_camera=True,
            post_category="MAIN",
            short_title="Caminar",
            hook_title="Camina en la mañana",
            caption="Texto inventado por Gemini",
            hashtags="#Salud #Caminar #Energia #Bienestar #NelHealthCoach",
            trend_alignment="Trend",
            media_type="REELS",
            scheduled_time=(now + timedelta(days=2)).isoformat(),
            schedule_reasoning="Razón",
            promote_in_ads=False,
            ads_daily_budget_usd=0.0,
            ads_duration_days=0,
            ads_recommendation="Orgánico.",
            has_keyword_cta=True,
            keyword="ENERGIA",
            target_link="https://nelhealthcoach.com",
            dm_message="DM inventado",
            public_reply_text="Reply inventado",
            publish_to_tiktok=True,
            tiktok_caption="",
        )
        norm = _normalize_proposal(
            raw,
            {"id": "tg_pending_1", "name": "caminar.mp4", "mimeType": "video/mp4"},
            now,
            fixed_caption=exact_cap,
        )
        self.assertEqual(norm.caption, exact_cap)
        self.assertNotIn("Recuerda, tu comida, tu mejor medicina.", norm.caption)
        self.assertFalse(norm.has_keyword_cta)
        self.assertEqual(norm.keyword, "")
        self.assertEqual(norm.dm_message, "")
        self.assertEqual(norm.public_reply_text, "")

        # When fixed_caption explicitly references a keyword CTA, keep it
        cap_with_kw = "Camina hoy. Comenta ENERGIA y te escribo."
        norm_kw = _normalize_proposal(
            raw,
            {"id": "tg_pending_2", "name": "caminar.mp4", "mimeType": "video/mp4"},
            now,
            fixed_caption=cap_with_kw,
        )
        self.assertEqual(norm_kw.caption, cap_with_kw)
        self.assertTrue(norm_kw.has_keyword_cta)
        self.assertEqual(norm_kw.keyword, "ENERGIA")

    async def test_telegram_video_submission_and_approval_uploads_to_publicaciones(self) -> None:
        from drive_service import MonthFolderResolution, load_state
        from gemini_agent import PostProposal

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            bot_ctrl, mock_tg_bot = _make_bot(tmp)
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            mock_tg_bot.edit_message_text = AsyncMock()
            now = bot_ctrl._get_reference_now()
            future_dt = (now + timedelta(days=2)).replace(microsecond=0)

            # 1) >20 MB rejected cleanly with Drive link
            big_status = MagicMock()
            big_msg = MagicMock()
            big_msg.video = SimpleNamespace(
                file_id="v_big",
                file_name="pesado.mp4",
                mime_type="video/mp4",
                file_size=25 * 1024 * 1024,
            )
            big_msg.document = None
            big_msg.caption = "Mi caption"
            big_msg.reply_text = AsyncMock(return_value=big_status)
            upd_big = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
                effective_message=big_msg,
            )
            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m12", False)), patch(
                "telegram_bot.resolve_month_publications_folder_id", return_value="pub_12"
            ):
                await bot_ctrl.handle_admin_video_submission(upd_big, SimpleNamespace(bot=MagicMock()))
            self.assertIn("20 MB", big_msg.reply_text.call_args.args[0])
            self.assertIn("https://drive.google.com/drive/folders/pub_12", big_msg.reply_text.call_args.args[0])

            # 2) <=20 MB accepted, fixed caption preserved, and approved -> uploaded to Publicaciones
            small_status = MagicMock()
            small_status.delete = AsyncMock()
            small_msg = MagicMock()
            small_msg.video = SimpleNamespace(
                file_id="v_small",
                file_name="ayuno_corto.mp4",
                mime_type="video/mp4",
                file_size=5 * 1024 * 1024,
            )
            small_msg.document = None
            small_msg.caption = "Ayunar con calma es salud."
            small_msg.reply_text = AsyncMock(return_value=small_status)
            upd_small = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
                effective_message=small_msg,
            )

            async def _fake_download(custom_path: str) -> None:
                Path(custom_path).write_bytes(b"mp4-content")

            tg_file_mock = MagicMock()
            tg_file_mock.download_to_drive = AsyncMock(side_effect=_fake_download)
            bot_ctx = SimpleNamespace(bot=MagicMock(get_file=AsyncMock(return_value=tg_file_mock)))

            fixed_prop = PostProposal(
                content_summary="Resumen",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="Ayuno",
                hook_title="Ayuno con calma",
                caption="Ayunar con calma es salud.",
                hashtags="#Ayuno #Salud #Energia #Metabolismo #NelHealthCoach",
                trend_alignment="Trend",
                media_type="REELS",
                scheduled_time=future_dt.isoformat(),
                schedule_reasoning="Razón",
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
                tiktok_caption="Ayunar con calma es salud.",
            )

            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m12", False)), patch(
                "telegram_bot.get_monthly_guidelines", return_value="=== PAUTAS DEL MES ==="
            ), patch("telegram_bot.fetch_social_trends_brief", return_value=""), patch(
                "telegram_bot._inspect_video_technical_specs", return_value=""
            ), patch("telegram_bot.generate_post_proposal", return_value=fixed_prop) as gen_mock:
                await bot_ctrl.handle_admin_video_submission(upd_small, bot_ctx)

            self.assertEqual(gen_mock.call_args.kwargs["fixed_caption"], "Ayunar con calma es salud.")
            self.assertEqual(len(bot_ctrl.pending_proposals), 1)
            pid = next(iter(bot_ctrl.pending_proposals))
            sess = bot_ctrl.pending_proposals[pid]
            self.assertTrue(sess.file_metadata.get("pending_drive_upload"))

            query_app = MagicMock()
            query_app.data = f"approve:{pid}"
            query_app.answer = AsyncMock()
            query_app.edit_message_text = AsyncMock()
            query_app.message = MagicMock()
            query_app.message.reply_text = AsyncMock()
            upd_app = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
                callback_query=query_app,
            )
            with patch("telegram_bot.get_monthly_doc_metadata", return_value={"id": "doc_12"}), patch(
                "telegram_bot.get_guidelines_text", return_value="=== PAUTAS DEL MES ==="
            ), patch(
                "telegram_bot.compute_next_numbering_and_filename",
                return_value=("1. ayuno_corto", "01. ayuno_corto.mp4"),
            ), patch("telegram_bot.resolve_month_publications_folder_id", return_value="pub_12"), patch(
                "telegram_bot.upload_file_to_drive",
                return_value={"id": "drive_up_99", "name": "01. ayuno_corto.mp4", "mimeType": "video/mp4"},
            ) as up_mock, patch("telegram_bot.append_entry_to_monthly_doc", return_value="docs_api"):
                await bot_ctrl.handle_callback(upd_app, SimpleNamespace())

            up_mock.assert_called_once()
            self.assertEqual(sess.file_metadata["id"], "drive_up_99")
            self.assertNotIn("pending_drive_upload", sess.file_metadata)
            st = load_state(bot_ctrl.settings.state_file_path)
            self.assertIn("drive_up_99", st["files"])
            self.assertEqual(st["files"]["drive_up_99"]["status"], "APPROVED")

    async def test_cmd_republicar_filters_live_ig_shows_overdue_and_deleted_with_drive_links(self) -> None:
        from drive_service import MonthFolderResolution, mark_file_state

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            now = bot_ctrl._get_reference_now()
            overdue_dt = (now - timedelta(hours=5)).replace(microsecond=0)

            # Live post on IG (should be hidden by default!)
            mark_file_state(
                "fid_live",
                "PUBLISHED",
                {
                    "name": "06. NEUROTOXICO pitillo.mp4",
                    "doc_header": "5. NEUROTOXICO pitillo",
                    "month_folder_id": "m12",
                    "media_id": "ig_live_1",
                    "published_at": "2026-12-05T10:00:00+00:00",
                },
                bot_ctrl.settings.state_file_path,
            )
            # Deleted post from IG (should be shown!)
            mark_file_state(
                "fid_deleted",
                "PUBLISHED",
                {
                    "name": "CAMINAR Y QUEMAR GRASA reel.mp4",
                    "doc_header": "2. CAMINAR Y QUEMAR GRASA reel",
                    "month_folder_id": "m12",
                    "media_id": "ig_deleted_99",
                    "published_at": "2026-12-04T10:00:00+00:00",
                },
                bot_ctrl.settings.state_file_path,
            )

            pautas_txt = (
                "=== PAUTAS DEL MES ===\n\n"
                "4. FITONCIDAS\n"
                f"Fecha: {overdue_dt.strftime('%d/%m/%Y')}\n"
                f"Horario: {overdue_dt.strftime('%H:%M')} hrs\n"
                "Pauta en Meta Ads: Orgánico.\n"
                "Título / Gancho: Árboles\n"
                "Caption:\nTexto.\n"
                "Hashtags: #Salud #Habitos #Energia #Metabolismo #NelHealthCoach\n"
            )
            month_files = [
                {"id": "fid_fit", "name": "05. FITONCIDAS.mp4", "mimeType": "video/mp4"},
            ]
            recent_ig = [{"id": "ig_live_1", "caption": "Neurotóxico"}]

            msg = MagicMock()
            msg.reply_text = AsyncMock()
            upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
                effective_message=msg,
            )

            with patch("telegram_bot.ensure_current_month_folder", return_value=MonthFolderResolution("m12", False)), patch(
                "telegram_bot.get_monthly_guidelines", return_value=pautas_txt
            ), patch("telegram_bot.list_month_media_files", return_value=month_files), patch(
                "telegram_bot.fetch_recent_instagram_media", AsyncMock(return_value=recent_ig)
            ), patch("telegram_bot.check_instagram_media_exists", AsyncMock(return_value=False)):
                await bot_ctrl.cmd_republicar(upd, SimpleNamespace())

            text_out = msg.reply_text.call_args.args[0]
            self.assertIn("05. FITONCIDAS.mp4", text_out)
            self.assertIn("https://drive.google.com/file/d/fid_fit/view", text_out)
            self.assertIn("CAMINAR Y QUEMAR GRASA reel.mp4", text_out)
            self.assertIn("https://drive.google.com/file/d/fid_deleted/view", text_out)
            self.assertNotIn("06. NEUROTOXICO pitillo.mp4", text_out)
            markup = msg.reply_text.call_args.kwargs["reply_markup"]
            cb_data = [btn.callback_data for row in markup.inline_keyboard for btn in row]
            self.assertIn("reopen_show_all:1", cb_data)

    async def test_cmd_status_shows_readable_queue_with_drive_links_instead_of_raw_job_ids(self) -> None:
        from apscheduler.triggers.date import DateTrigger
        from gemini_agent import PostProposal
        from telegram_bot import ProposalSession

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            bot_ctrl.scheduler = AsyncIOScheduler(timezone=bot_ctrl.settings.tzinfo)
            future_dt = (bot_ctrl._get_reference_now() + timedelta(days=2)).replace(hour=19, minute=30, second=0, microsecond=0)

            prop = PostProposal(
                content_summary="Resumen",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="Primitivos",
                hook_title="Gancho",
                caption="Texto.\n\nRecuerda, tu comida, tu mejor medicina.",
                hashtags="#Salud #Habitos #Energia #Metabolismo #NelHealthCoach",
                trend_alignment="Trend",
                media_type="REELS",
                scheduled_time=future_dt.isoformat(),
                schedule_reasoning="Razón",
                promote_in_ads=True,
                ads_daily_budget_usd=4.0,
                ads_duration_days=5,
                ads_recommendation="SÍ",
                has_keyword_cta=False,
                keyword="",
                target_link="",
                dm_message="",
                public_reply_text="",
                publish_to_tiktok=True,
                tiktok_caption="Texto",
            )
            sess = ProposalSession(
                proposal_id="854ceadc7c",
                month_folder_id="m12",
                file_metadata={"id": "fid_prim_7", "name": "07. PRIMITIVOS.mp4", "mimeType": "video/mp4"},
                guidelines_text="=== PAUTAS ===",
                proposal=prop,
                status="scheduled",
                doc_header="6. PRIMITIVOS",
            )
            bot_ctrl.pending_proposals["854ceadc7c"] = sess
            bot_ctrl.scheduler.add_job(
                bot_ctrl.execute_publication,
                trigger=DateTrigger(run_date=future_dt),
                args=["854ceadc7c"],
                id="publish_854ceadc7c",
            )

            msg = MagicMock()
            msg.reply_text = AsyncMock()
            upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
                effective_message=msg,
            )
            await bot_ctrl.cmd_status(upd, SimpleNamespace())

            status_out = msg.reply_text.call_args.args[0]
            self.assertIn("6. PRIMITIVOS", status_out)
            self.assertIn("07. PRIMITIVOS.mp4", status_out)
            self.assertIn("https://drive.google.com/file/d/fid_prim_7/view", status_out)
            self.assertIn("REELS · Ads", status_out)
            self.assertIn("@nelhealthcoachoficial", status_out)
            self.assertNotIn("publish_854ceadc7c", status_out)

    async def test_pautas_list_shows_view_all_toggle_and_allows_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            bot_ctrl._send_long_html_message = AsyncMock()
            bot_ctrl._send_admin_message = AsyncMock()

            doc_text = (
                "=== PAUTAS DEL MES ===\n"
                "01. DOMINADAS [PUBLICADO]\n"
                "Fecha: Lunes 07/12/2026\nHorario: 19:30 hrs\nPauta en Meta Ads: Orgánico.\n"
                "Título / Gancho: Fuerza\nCaption: Fuerza real después de los 50.\nHashtags: #a #b #c #d #e\n\n"
                "02. PRIMITIVOS\n"
                "Fecha: Viernes 11/12/2026\nHorario: 19:30 hrs\nPauta en Meta Ads: Orgánico.\n"
                "Título / Gancho: Biología\nCaption: Biología primitiva moderna.\nHashtags: #a #b #c #d #e\n"
            )
            month_files = [
                {"id": "f_dom", "name": "01. DOMINADAS.mp4", "mimeType": "video/mp4"},
                {"id": "f_prim", "name": "02. PRIMITIVOS.mp4", "mimeType": "video/mp4"},
            ]

            with patch(
                "telegram_bot.ensure_current_month_folder",
                return_value=MonthFolderResolution("m12", False),
            ), patch(
                "telegram_bot.get_monthly_guidelines", return_value=doc_text
            ), patch(
                "telegram_bot.list_month_media_files", return_value=month_files
            ), patch(
                "telegram_bot.fetch_recent_instagram_media", AsyncMock(return_value=[])
            ):
                await bot_ctrl._render_pautas_list_and_send(show_all=False)
                msg_unpub = bot_ctrl._send_long_html_message.call_args.args[0]
                markup_unpub = bot_ctrl._send_long_html_message.call_args.kwargs["reply_markup"]
                self.assertIn("02. PRIMITIVOS", msg_unpub)
                self.assertIn("Omitidas por ya publicadas (1)", msg_unpub)
                cb_datas = [b.callback_data for row in markup_unpub.inline_keyboard for b in row]
                self.assertIn("pauta_show_all:1", cb_datas)

                await bot_ctrl._render_pautas_list_and_send(show_all=True)
                msg_all = bot_ctrl._send_long_html_message.call_args.args[0]
                self.assertIn("Todas las pautas en", msg_all)
                self.assertIn("01. DOMINADAS [PUBLICADO]", msg_all)
                self.assertIn("02. PRIMITIVOS", msg_all)

                query = MagicMock()
                upd = SimpleNamespace(
                    effective_chat=SimpleNamespace(id=1001),
                    effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
                )
                with patch(
                    "telegram_bot.unmark_entry_published_in_monthly_doc", return_value="docs_api"
                ) as unmark_doc, patch(
                    "telegram_bot.clear_drive_file_published"
                ) as clear_drv:
                    await bot_ctrl._handle_pauta_callback(upd, query, "pauta_reopen", "p0")
                    unmark_doc.assert_called_once()
                    clear_drv.assert_called_once()
                    reopen_text = bot_ctrl._send_admin_message.call_args.kwargs["text"]
                    self.assertIn("Reabierta por Julio José Adam Martínez", reopen_text)

    async def test_cmd_calendario_distinguishes_queued_vs_unscheduled_doc_entries(self) -> None:
        from gemini_agent import PostProposal
        from telegram_bot import ProposalSession

        with tempfile.TemporaryDirectory() as tmpdir:
            bot_ctrl, _ = _make_bot(Path(tmpdir))
            bot_ctrl._send_long_html_message = AsyncMock()
            now = bot_ctrl._get_reference_now()
            day_queued = now + timedelta(days=1)
            day_unsched = now + timedelta(days=2)

            doc_text = (
                "=== PAUTAS DEL MES ===\n"
                "01. EN COLA\n"
                f"Fecha: {day_queued.strftime('%d/%m/%Y')}\nHorario: 07:30 hrs\nPauta en Meta Ads: Orgánico.\n"
                "Título / Gancho: Uno\nCaption: Texto uno.\nHashtags: #a #b #c #d #e\n\n"
                "02. SOLO EN DOC\n"
                f"Fecha: {day_unsched.strftime('%d/%m/%Y')}\nHorario: 19:30 hrs\nPauta en Meta Ads: Orgánico.\n"
                "Título / Gancho: Dos\nCaption: Texto dos.\nHashtags: #a #b #c #d #e\n"
            )
            prop = PostProposal(
                content_summary="Resumen",
                has_presenter_on_camera=True,
                post_category="MAIN",
                short_title="EN COLA",
                hook_title="Uno",
                caption="Texto uno.",
                hashtags="#a #b #c #d #e",
                trend_alignment="Trend",
                media_type="REELS",
                scheduled_time=day_queued.replace(hour=7, minute=30, second=0, microsecond=0).isoformat(),
                schedule_reasoning="R",
                promote_in_ads=False,
                ads_daily_budget_usd=0.0,
                ads_duration_days=0,
                ads_recommendation="No",
                has_keyword_cta=False,
                keyword="",
                target_link="",
                dm_message="",
                public_reply_text="",
            )
            bot_ctrl.pending_proposals["job_q"] = ProposalSession(
                proposal_id="job_q",
                month_folder_id="m12",
                file_metadata={"id": "fq", "name": "01. EN COLA.mp4"},
                guidelines_text=doc_text,
                proposal=prop,
                status="scheduled",
                doc_header="01. EN COLA",
            )
            upd = SimpleNamespace(
                effective_chat=SimpleNamespace(id=1001),
                effective_user=SimpleNamespace(id=1001, full_name="Julio José Adam Martínez"),
            )
            with patch(
                "telegram_bot.ensure_current_month_folder",
                return_value=MonthFolderResolution("m12", False),
            ), patch("telegram_bot.get_monthly_guidelines", return_value=doc_text):
                await bot_ctrl.cmd_calendario(upd, SimpleNamespace())

            cal_out = bot_ctrl._send_long_html_message.call_args.args[0]
            self.assertIn("🕒 01. EN COLA (07:30 · en cola)", cal_out)
            self.assertIn("⚠️ 02. SOLO EN DOC (19:30 · SIN PROGRAMAR, usa /pautas)", cal_out)


if __name__ == "__main__":
    unittest.main()
