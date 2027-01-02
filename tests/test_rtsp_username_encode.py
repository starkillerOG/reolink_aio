from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from reolink_aio.api import Host


class TestRtspUsernameEncode(unittest.IsolatedAsyncioTestCase):
    async def _make_host(self, username: str, password: str = "sec@ret") -> Host:
        host = Host("192.168.1.10", username, password)
        host._stream_channels = [0]
        host._rtsp_port = 554
        host._enc_settings = {0: {"mainStream": {"vType": "h264"}, "subStream": {"vType": "h264"}}}
        return host

    async def test_get_rtsp_stream_source_percent_encodes_username(self) -> None:
        cases = [
            ("admin", "rtsp://admin:sec%40ret@192.168.1.10:554/h264Preview_01_sub"),
            ("my user", "rtsp://my%20user:sec%40ret@192.168.1.10:554/h264Preview_01_sub"),
            ("max@home", "rtsp://max%40home:sec%40ret@192.168.1.10:554/h264Preview_01_sub"),
            ("a:b", "rtsp://a%3Ab:sec%40ret@192.168.1.10:554/h264Preview_01_sub"),
            ("a/b", "rtsp://a%2Fb:sec%40ret@192.168.1.10:554/h264Preview_01_sub"),
        ]
        for username, expected in cases:
            host = await self._make_host(username)
            try:
                url = await host.get_rtsp_stream_source(0, stream="sub", check=False)
                self.assertEqual(url, expected)
            finally:
                await host._aiohttp_session.close()

    async def test_check_rtsp_url_strips_encoded_credentials_for_describe(self) -> None:
        host = await self._make_host("my user", "p@ss")
        try:
            mock_conn = AsyncMock()
            mock_conn.send_request.return_value = MagicMock(status=200, status_msg="OK", data=b"")
            mock_cm = AsyncMock()
            mock_cm.__aenter__.return_value = mock_conn
            mock_cm.__aexit__.return_value = False

            url = await host.get_rtsp_stream_source(0, stream="sub", check=False)
            assert url is not None
            with patch("reolink_aio.api.RTSPConnection", return_value=mock_cm) as rtsp_cls:
                ok = await host._check_rtsp_url(url, 0, "sub")

            self.assertTrue(ok)
            rtsp_cls.assert_called_once()
            self.assertEqual(rtsp_cls.call_args.kwargs["username"], "my user")
            self.assertEqual(rtsp_cls.call_args.kwargs["password"], "p@ss")
            describe_url = mock_conn.send_request.call_args_list[0].args[1]
            self.assertEqual(describe_url, "rtsp://192.168.1.10:554/h264Preview_01_sub")
        finally:
            await host._aiohttp_session.close()

    async def test_get_rtsp_url_mapping_encodes_username(self) -> None:
        host = await self._make_host("my user", "p@ss")
        try:
            host.map_channel_json_response(
                [
                    {
                        "cmd": "GetRtspUrl",
                        "code": 0,
                        "value": {
                            "rtspUrl": {
                                "channel": 0,
                                "mainStream": "rtsp://192.168.1.10:554/h264Preview_01_main",
                                "subStream": "rtsp://192.168.1.10:554/h264Preview_01_sub",
                            }
                        },
                    }
                ],
                0,
            )
            self.assertEqual(host._rtsp_mainStream[0], "rtsp://my%20user:p%40ss@192.168.1.10:554/h264Preview_01_main")
            self.assertEqual(host._rtsp_subStream[0], "rtsp://my%20user:p%40ss@192.168.1.10:554/h264Preview_01_sub")
        finally:
            await host._aiohttp_session.close()

    async def test_autotrack_and_fallback_rtsp_urls_encode_username(self) -> None:
        host = await self._make_host("my user", "p@ss")
        try:
            autotrack_url = await host.get_rtsp_stream_source(0, stream="autotrack", check=False)
            self.assertEqual(autotrack_url, "rtsp://my%20user:p%40ss@192.168.1.10:554/Preview_01_autotrack")

            with patch.object(host, "_check_rtsp_url", new=AsyncMock(side_effect=[False, True])) as mock_check:
                h265_url = await host.get_rtsp_stream_source(0, stream="sub", check=True)
            self.assertEqual(h265_url, "rtsp://my%20user:p%40ss@192.168.1.10:554/h265Preview_01_sub")
            self.assertEqual(mock_check.call_count, 2)

            with patch.object(host, "_check_rtsp_url", new=AsyncMock(side_effect=[False, False, True])) as mock_check:
                fallback_url = await host.get_rtsp_stream_source(0, stream="sub", check=True)
            self.assertEqual(fallback_url, "rtsp://my%20user:p%40ss@192.168.1.10:554/Preview_01_sub")
            self.assertEqual(mock_check.call_count, 3)
        finally:
            await host._aiohttp_session.close()
