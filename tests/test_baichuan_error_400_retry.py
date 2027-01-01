from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from xml.etree import ElementTree as XML

from reolink_aio.baichuan.baichuan import Baichuan
from reolink_aio.exceptions import ApiError

BATTERY = "<item><battery>1</battery></item>"
WIRED = "<item><battery>0</battery></item>"
NO_KEY = "<item><noAudio>0</noAudio></item>"  # older NVR firmware does not report "battery"


def _error(code: int) -> ApiError:
    return ApiError(f"received status code {code}", rspCode=code)


class TestBaichuanError400Retry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.baichuan = Baichuan(
            host="127.0.0.1",
            username="user",
            password="password",
            http_api=SimpleNamespace(nvr_name="test", _updating=False, _channels=[]),
        )
        self.baichuan._logged_in = True  # noqa: SLF001
        self.baichuan._connect_if_needed = AsyncMock()  # type: ignore[method-assign]
        self.baichuan._aes_encrypt = Mock(side_effect=lambda body: body)  # type: ignore[method-assign]
        self.baichuan._decrypt = Mock(return_value="<ok/>")  # type: ignore[method-assign]
        self.connection = SimpleNamespace(send=AsyncMock(side_effect=_error(400)))
        self.baichuan._connection = self.connection  # type: ignore[assignment]  # noqa: SLF001
        patcher = patch("reolink_aio.baichuan.baichuan.asyncio.sleep", new_callable=AsyncMock)
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def _set_abilities(self, *channels: str) -> None:
        self.baichuan._abilities = {ch: {None: XML.fromstring(xml)} for ch, xml in enumerate(channels)}  # noqa: SLF001
        self.baichuan._abilities[None] = {None: XML.fromstring("<support/>")}  # noqa: SLF001
        self.baichuan.http_api._channels = list(range(len(channels)))  # noqa: SLF001

    async def _send_rejected(self, channel: int | None) -> None:
        with self.assertRaises(ApiError):
            await self.baichuan.send(cmd_id=318, channel=channel)
        self.assertEqual(self.connection.send.await_count, 3)

    def _assert_waits(self, count: int) -> None:
        self.assertEqual([call.args for call in self.sleep.await_args_list], [(1.5,)] * count)

    async def test_wired_channel_retries_without_waiting(self) -> None:
        for xml in (WIRED, NO_KEY):
            with self.subTest(xml=xml):
                self.connection.send.reset_mock()
                self._set_abilities(xml)
                await self._send_rejected(channel=0)
                self._assert_waits(0)

    async def test_battery_channel_waits(self) -> None:
        self._set_abilities(WIRED, BATTERY)
        await self._send_rejected(channel=1)
        self._assert_waits(2)

    async def test_wired_channel_next_to_battery_channel_does_not_wait(self) -> None:
        self._set_abilities(WIRED, BATTERY)
        await self._send_rejected(channel=0)
        self._assert_waits(0)

    async def test_host_command_waits_only_with_a_battery_channel(self) -> None:
        self._set_abilities(WIRED, NO_KEY)
        await self._send_rejected(channel=None)
        self._assert_waits(0)

        self.connection.send.reset_mock()
        self._set_abilities(WIRED, BATTERY)
        await self._send_rejected(channel=None)
        self._assert_waits(2)

    async def test_waits_while_abilities_are_unknown(self) -> None:
        await self._send_rejected(channel=0)
        self._assert_waits(2)

    async def test_wired_channel_can_succeed_on_retry(self) -> None:
        self._set_abilities(WIRED)

        async def send(data: bytes, *_args) -> tuple[bytes, int, bytes]:
            if self.connection.send.await_count == 1:
                raise _error(400)
            return data[:24], 24, b""

        self.connection.send.side_effect = send
        self.assertEqual(await self.baichuan.send(cmd_id=318, channel=0), "<ok/>")
        self._assert_waits(0)

    async def test_other_errors_are_not_retried(self) -> None:
        self._set_abilities(BATTERY)
        self.connection.send.side_effect = _error(405)
        with self.assertRaises(ApiError):
            await self.baichuan.send(cmd_id=318, channel=0)
        self.assertEqual(self.connection.send.await_count, 1)
        self._assert_waits(0)
