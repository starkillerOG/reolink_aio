"""Privacy mode when a host starts with cached data and a known HTTPS port."""

import json
import unittest
from time import time
from unittest.mock import AsyncMock, Mock, patch

from reolink_aio.api import Host
from reolink_aio.exceptions import ReolinkConnectionError, ReolinkTimeoutError


class TestPrivacyStartup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.session = Mock(closed=False)
        self.session.post = AsyncMock(
            side_effect=AssertionError("unexpected HTTPS request")
        )
        self.host = Host(
            "camera.test",
            "user",
            "",
            port=443,
            use_https=True,
            aiohttp_get_session_callback=lambda: self.session,
        )
        self.probe = self.enterContext(
            patch.object(self.host.baichuan, "get_privacy_mode", new_callable=AsyncMock)
        )

    def report_privacy_mode(self, enabled: bool) -> None:
        self.host.baichuan._privacy_mode[0] = enabled
        self.host.baichuan.last_privacy_check = time()

    async def test_privacy_on_restores_cached_host_data(self) -> None:
        host_data = [
            {
                "cmd": "GetLocalLink",
                "code": 0,
                "value": {
                    "LocalLink": {"activeLink": "Wi-Fi", "mac": "02:00:00:00:00:01"}
                },
            }
        ]
        self.host.set_raw_host_data(json.dumps({"host": host_data, "channel": []}))
        self.probe.side_effect = lambda: self.report_privacy_mode(True)

        with (
            patch.object(self.host.baichuan, "get_host_data", new_callable=AsyncMock),
            patch.object(
                self.host.baichuan, "get_channel_data", new_callable=AsyncMock
            ),
        ):
            await self.host.get_host_data()

        self.assertTrue(self.host.wifi_connection())
        self.probe.assert_awaited_once_with()
        self.session.post.assert_not_awaited()

    async def test_privacy_off_continues_to_https_login(self) -> None:
        self.host.set_raw_host_data('{"host": []}')
        self.probe.side_effect = lambda: self.report_privacy_mode(False)
        response = [{"code": 0, "value": {"Token": {"leaseTime": 600, "name": "test"}}}]

        with patch.object(
            self.host, "send", new_callable=AsyncMock, return_value=response
        ) as send:
            await self.host.login()

        self.probe.assert_awaited_once_with()
        send.assert_awaited_once()
        self.assertTrue(self.host.session_active)

    async def test_no_cached_host_data_skips_probe(self) -> None:
        with patch.object(
            self.host, "send", side_effect=ReolinkTimeoutError("HTTPS timeout")
        ):
            with self.assertRaises(ReolinkTimeoutError):
                await self.host.login()

        self.probe.assert_not_awaited()

    async def test_failed_probe_allows_https_retries(self) -> None:
        self.host.set_raw_host_data('{"host": []}')
        self.probe.side_effect = ReolinkConnectionError("Baichuan unavailable")

        with patch.object(
            self.host, "send", side_effect=ReolinkTimeoutError("HTTPS timeout")
        ) as send:
            for _ in range(2):
                with self.assertRaises(ReolinkTimeoutError):
                    await self.host.login()

        self.probe.assert_awaited_once_with()
        self.assertEqual(send.await_count, 2)
