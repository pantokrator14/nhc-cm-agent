"""Tests for transient error retries in `meta_publisher._publish_container`."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

import meta_publisher


def _json_response(status_code: int, payload: dict) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        json=payload,
        request=httpx.Request("POST", "https://graph.facebook.com/v21.0/ig1/media_publish"),
    )


class TestPublishContainerRetries(unittest.IsolatedAsyncioTestCase):
    async def test_retries_on_transient_2207032_and_succeeds(self) -> None:
        transient_resp = _json_response(
            400,
            {
                "error": {
                    "message": "Fatal",
                    "code": -1,
                    "error_subcode": 2207032,
                    "error_user_title": "No se puede crear el contenido multimedia",
                    "error_user_msg": "Error al crear el contenido multimedia. Vuelve a intentarlo.",
                }
            },
        )
        ok_resp = _json_response(200, {"id": "179999999"})

        client = MagicMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(side_effect=[transient_resp, ok_resp])

        with patch("meta_publisher.asyncio.sleep", new=AsyncMock()) as mock_sleep:
            media_id = await meta_publisher._publish_container(
                client=client,
                ig_user_id="ig1",
                creation_id="18116376707179891",
                access_token="tok",
                retry_delays=(5.0, 10.0),
            )

        self.assertEqual(media_id, "179999999")
        self.assertEqual(client.post.await_count, 2)
        mock_sleep.assert_awaited_once_with(5.0)

    async def test_does_not_retry_on_non_transient_error(self) -> None:
        auth_resp = _json_response(
            400,
            {
                "error": {
                    "message": "Invalid OAuth access token.",
                    "code": 190,
                    "error_subcode": 463,
                }
            },
        )

        client = MagicMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(return_value=auth_resp)

        with patch("meta_publisher.asyncio.sleep", new=AsyncMock()) as mock_sleep:
            with self.assertRaises(meta_publisher.MetaPublisherError) as ctx:
                await meta_publisher._publish_container(
                    client=client,
                    ig_user_id="ig1",
                    creation_id="18116376707179891",
                    access_token="tok",
                    retry_delays=(5.0, 10.0),
                )

        self.assertIn("code=190", str(ctx.exception))
        self.assertEqual(client.post.await_count, 1)
        mock_sleep.assert_not_awaited()

    async def test_raises_after_exhausting_transient_retries(self) -> None:
        transient_resp = _json_response(
            400,
            {
                "error": {
                    "message": "Fatal",
                    "code": -1,
                    "error_subcode": 2207032,
                }
            },
        )

        client = MagicMock(spec=httpx.AsyncClient)
        client.post = AsyncMock(return_value=transient_resp)

        with patch("meta_publisher.asyncio.sleep", new=AsyncMock()) as mock_sleep:
            with self.assertRaises(meta_publisher.MetaPublisherError) as ctx:
                await meta_publisher._publish_container(
                    client=client,
                    ig_user_id="ig1",
                    creation_id="18116376707179891",
                    access_token="tok",
                    retry_delays=(5.0, 10.0),
                )

        self.assertIn("subcode=2207032", str(ctx.exception))
        self.assertEqual(client.post.await_count, 3)
        self.assertEqual(mock_sleep.await_count, 2)


if __name__ == "__main__":
    unittest.main()
