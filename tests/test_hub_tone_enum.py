from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from reolink_aio.api import Host
from reolink_aio.enums import HubToneEnum


class TestHubToneEnum(unittest.IsolatedAsyncioTestCase):
    def test_custom_ringtone_id_10_maps_to_custom(self) -> None:
        self.assertEqual(HubToneEnum(10), HubToneEnum.custom)
        self.assertEqual(HubToneEnum(10).name, "custom")

    async def test_set_hub_audio_accepts_custom_tone_id_10(self) -> None:
        host = Host("192.168.1.10", "admin", "secret")
        host._channels = [0]
        host._is_hub = True
        host._capabilities = {0: {None: {"hub_audio", "doorbell"}}}
        host._visitor_ringtone = {0: 1}
        host.is_doorbell = lambda ch: True  # type: ignore[method-assign]
        host.send_setting = AsyncMock()  # type: ignore[method-assign]
        try:
            await host.set_hub_audio(0, visitor_tone_id=10, alarm_tone_id=10)
            host.send_setting.assert_awaited_once_with(
                [{"cmd": "SetDeviceAudioCfg", "action": 0, "param": {"DeviceAudioCfg": {"channel": 0, "alarmRingToneId": 10, "ringToneId": 10}}}]
            )
        finally:
            await host._aiohttp_session.close()
