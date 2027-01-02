import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from reolink_aio.api import Host
from reolink_aio.baichuan.baichuan import Baichuan
from reolink_aio.exceptions import ReolinkError


def _make_baichuan() -> Baichuan:
    host = Host("192.0.2.1", "admin", "password", aiohttp_get_session_callback=MagicMock)
    return Baichuan("192.0.2.1", "admin", "password", host)


class TestBaichuanLogicGuards(unittest.IsolatedAsyncioTestCase):
    async def test_parse_xml_handles_malformed_xml_gracefully(self) -> None:
        bc = _make_baichuan()
        # Must not raise XML.ParseError on malformed XML from push/webhook callbacks
        bc._parse_xml(145, "<broken><xml")

    async def test_unsubscribe_webhook_clears_flag_when_send_fails(self) -> None:
        bc = _make_baichuan()
        bc._webhook_subscribed = True
        bc._webhook_server = MagicMock()
        bc._webhook_server.stop = AsyncMock()

        with patch.object(bc, "send", AsyncMock(side_effect=ReolinkError("send failed"))):
            await bc._unsubscribe_webhook()

        self.assertFalse(bc._webhook_subscribed)
        bc._webhook_server.stop.assert_awaited_once()

    async def test_logout_closes_connection_even_when_not_logged_in(self) -> None:
        bc = _make_baichuan()
        bc._logged_in = False
        mock_conn = MagicMock()
        mock_conn.close = AsyncMock()
        bc._connection = mock_conn

        await bc.logout()

        mock_conn.close.assert_awaited_once()

    async def test_set_isp_sends_cmd_25_when_only_daynight_changed(self) -> None:
        bc = _make_baichuan()
        isp_xml = "<body version='1.1'><InputAdvanceCfg><DayNight><mode>auto</mode></DayNight></InputAdvanceCfg></body>"
        mock_send = AsyncMock(side_effect=[isp_xml, ""])

        with patch.object(bc, "send", mock_send):
            await bc.SetIsp(Isp={"channel": 0, "dayNight": "Black&White"})

        self.assertEqual(mock_send.await_count, 2)
        second_call = mock_send.await_args_list[1]
        self.assertEqual(second_call.kwargs["cmd_id"], 25)
        self.assertEqual(second_call.kwargs["body"].find("InputAdvanceCfg/DayNight/mode").text, "blackAndWhite")
