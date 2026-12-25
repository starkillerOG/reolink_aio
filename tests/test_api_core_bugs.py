import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from reolink_aio import templates
from reolink_aio.api import Host
from reolink_aio.exceptions import ApiError, LoginError, UnexpectedDataError


def _make_host() -> Host:
    host = Host("192.0.2.1", "admin", "password", use_https=True, port=443, aiohttp_get_session_callback=MagicMock)
    host._channels = [0, 1]
    host._stream_channels = [0, 1]
    host._num_channels = 2
    host._is_nvr = True
    return host


class TestApiCoreBugs(unittest.IsolatedAsyncioTestCase):
    async def test_post_recording_time_list_does_not_mutate_cache(self) -> None:
        host = _make_host()
        host._recording_range = {0: {"postRec": ["15 Seconds", "30 Seconds"]}}
        with patch.object(host, "supported", return_value=True):
            first = host.post_recording_time_list(0)
            second = host.post_recording_time_list(0)

        self.assertEqual(first, ["15 Seconds", "30 Seconds", "Auto"])
        self.assertEqual(second, ["15 Seconds", "30 Seconds", "Auto"])
        self.assertEqual(host._recording_range[0]["postRec"], ["15 Seconds", "30 Seconds"])

    async def test_login_try_ports_restores_port_and_https_on_failure(self) -> None:
        host = _make_host()
        host._port = 8443
        host.enable_https(False)
        original_url = host._url

        with (
            patch.object(host.baichuan, "get_abilities", AsyncMock(side_effect=LoginError("no baichuan"))),
            patch.object(host, "login", AsyncMock(side_effect=LoginError("auth failed"))),
        ):
            with self.assertRaises(LoginError):
                await host._login_try_ports()

        self.assertEqual(host._port, 8443)
        self.assertFalse(host._use_https)
        self.assertEqual(host._url, original_url)

    async def test_get_states_partial_wake_dict_no_key_error(self) -> None:
        host = _make_host()
        host._capabilities = {0: ["battery"], 1: ["battery"]}
        with (
            patch.object(host, "camera_online", return_value=True),
            patch.object(host, "supported", side_effect=lambda ch, cap: cap == "battery"),
            patch.object(host, "send", AsyncMock(return_value=[])),
            patch.object(host, "map_channels_json_response"),
            patch.object(host.baichuan, "get_states", AsyncMock()),
        ):
            await host.get_states(cmd_list={"GetEnc": {None: 1, 0: 1, 1: 1}}, wake={0: True})

    async def test_get_host_data_removes_adjacent_nvt_channels_without_skipping(self) -> None:
        host = _make_host()
        host._channels = [0, 1, 2]
        host._stream_channels = [0, 1, 2]
        host._num_channels = 3
        host._chn_name = {0: "NVT", 1: "NVT", 2: "Front"}

        with (
            patch.object(host, "send", AsyncMock(return_value=[])),
            patch.object(host, "map_host_json_response"),
            patch.object(host.baichuan, "get_host_data", AsyncMock()),
            patch.object(host, "construct_capabilities"),
            patch.object(host, "camera_name", side_effect=lambda ch: "NVT" if ch in (0, 1) else "Front"),
            patch.object(host, "camera_model", return_value="IPC"),
            patch.object(host, "map_channel_json_response"),
            patch.object(host, "map_channels_json_response"),
            patch.object(host, "api_version", return_value=0),
            patch.object(host, "get_states", AsyncMock()),
        ):
            await host.get_host_data()

        self.assertEqual(host._channels, [2])
        self.assertEqual(host._other_brand_channels, [0, 1])

    async def test_set_spotlight_false_succeeds(self) -> None:
        host = _make_host()
        with (
            patch.object(host, "set_spotlight_lighting_schedule", AsyncMock()) as mock_sched,
            patch.object(host, "set_whiteled", AsyncMock()) as mock_whiteled,
        ):
            await host.set_spotlight(0, False)

        mock_sched.assert_not_awaited()
        mock_whiteled.assert_awaited_once_with(0, False, 100, 1)

    async def test_send_setting_raises_api_error_when_value_rspcode_nonzero_without_error_key(self) -> None:
        host = _make_host()
        with patch.object(host, "send", AsyncMock(return_value=[{"cmd": "SetWhiteLed", "code": 0, "value": {"rspCode": 400}}])):
            with self.assertRaises(ApiError) as ctx:
                await host.send_setting([{"cmd": "SetWhiteLed", "param": {}}])
        self.assertEqual(ctx.exception.rspCode, 400)

        with patch.object(host, "send", AsyncMock(return_value=[])):
            with self.assertRaises(UnexpectedDataError):
                await host.send_setting([{"cmd": "SetWhiteLed", "param": {}}])

        with patch.object(host, "send", AsyncMock(return_value=[{"cmd": "SetWhiteLed", "code": 1, "value": None, "error": None}])):
            with self.assertRaises(UnexpectedDataError):
                await host.send_setting([{"cmd": "SetWhiteLed", "param": {}}])

    async def test_parse_json_retry_does_not_mutate_caller_body(self) -> None:
        host = _make_host()
        caller_body = [
            {"cmd": "GetA", "action": 0, "param": {}},
            {"cmd": "GetB", "action": 0, "param": {}},
            {"cmd": "GetC", "action": 0, "param": {}},
        ]
        snapshot = list(caller_body)
        filtered_idxs = {0: ("GetA", -8)}

        with (
            patch("reolink_aio.api.asyncio.sleep", AsyncMock()),
            patch.object(host, "send", AsyncMock(return_value=[{"cmd": "GetB", "code": 0}, {"cmd": "GetC", "code": 0}])),
        ):
            result = await host._parse_json('[{"cmd":"GetB","code":0}]', filtered_idxs, caller_body, None, retry=2)

        self.assertEqual(caller_body, snapshot)
        self.assertEqual(len(result), 3)

    async def test_onvif_subscribe_does_not_mutate_templates_headers(self) -> None:
        host = _make_host()
        original_headers = templates.HEADERS.copy()
        sub_xml = (
            '<Envelope xmlns:wsa="http://www.w3.org/2005/08/addressing" '
            'xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2">'
            "<Body><wsnt:SubscribeResponse>"
            "<wsnt:SubscriptionReference><wsa:Address>http://192.0.2.1/sub</wsa:Address></wsnt:SubscriptionReference>"
            "<wsnt:CurrentTime>2026-12-25T20:00:00Z</wsnt:CurrentTime>"
            "<wsnt:TerminationTime>2026-12-25T20:15:00Z</wsnt:TerminationTime>"
            "</wsnt:SubscribeResponse></Body></Envelope>"
        )
        mock_sub_send = AsyncMock(return_value=sub_xml)
        with (
            patch.object(
                host,
                "get_digest",
                AsyncMock(return_value={"UsernameToken": "t", "Username": "u", "PasswordDigest": "d", "Nonce": "n", "Created": "c"}),
            ),
            patch.object(host, "subscription_send", mock_sub_send),
        ):
            await host.subscribe(webhook_url="http://127.0.0.1/hook")

        mock_sub_send.assert_awaited_once()
        self.assertEqual(templates.HEADERS, original_headers)
