import asyncio
import io
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from zipfile import ZipFile

from reolink_aio.api import Host
from reolink_aio.exceptions import (
    ApiError,
    InvalidContentTypeError,
    ReolinkTimeoutError,
    UnexpectedDataError,
)
from reolink_aio.software_version import NewSoftwareVersion, SoftwareVersion


def _make_host() -> Host:
    host = Host("192.0.2.1", "admin", "password", use_https=True, port=443, aiohttp_get_session_callback=MagicMock)
    host._channels = [0]
    host._stream_channels = [0]
    host._num_channels = 1
    return host


class TestResourceLeaksAndGuards(unittest.IsolatedAsyncioTestCase):
    async def test_hdd_storage_guards_zero_capacity_and_negative_index(self) -> None:
        host = _make_host()
        host._hdd_info = [{"size": 10, "capacity": 0}]
        self.assertEqual(host.hdd_storage(0), 0)
        self.assertEqual(host.hdd_storage(-1), 0)
        self.assertEqual(host.hdd_storage(1), 0)

    async def test_upload_firmware_releases_response_and_guards_missing_pak(self) -> None:
        host = _make_host()
        buf = io.BytesIO()
        with ZipFile(buf, "w") as zf:
            zf.writestr("readme.txt", "no pak here")

        mock_resp = MagicMock()
        mock_resp.read = AsyncMock(return_value=buf.getvalue())
        mock_resp.release = MagicMock()

        with (
            patch.object(host, "supported", return_value=True),
            patch.object(host, "send_reolink_com", AsyncMock(side_effect=[{}, mock_resp])),
        ):
            with self.assertRaises(UnexpectedDataError):
                await host.upload_firmware(0, NewSoftwareVersion("v3.0.0.100_23010100", download_url="https://example.com/fw.zip"))

        mock_resp.release.assert_called_once()
        self.assertFalse(host._updating)

    async def test_send_releases_response_on_decode_error_but_not_octet_stream(self) -> None:
        host = _make_host()
        host._aiohttp_session = MagicMock(closed=False)

        bad_resp = MagicMock()
        bad_resp.content_type = "text/html"
        bad_resp.charset = "utf-8"
        bad_resp.text = AsyncMock(side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"))
        bad_resp.release = MagicMock()
        host._aiohttp_session.post = AsyncMock(return_value=bad_resp)

        with patch.object(host, "_login_open_port", AsyncMock()):
            with self.assertRaises(InvalidContentTypeError):
                await host.send([{"cmd": "GetDevInfo"}], retry=1)
        bad_resp.release.assert_called_once()

        stream_resp = MagicMock()
        stream_resp.status = 200
        stream_resp.content_type = "application/octet-stream"
        stream_resp.release = MagicMock()
        host._aiohttp_session.get = AsyncMock(return_value=stream_resp)

        with patch.object(host, "_login_open_port", AsyncMock()):
            res = await host.send([], {"cmd": "Download"}, expected_response_type="application/octet-stream", retry=1)
        self.assertIs(res, stream_resp)
        stream_resp.release.assert_not_called()

        # Verify single release on HTTP 500, 404 retry, wrong content-type, and normal JSON success
        err500_resp = MagicMock(status=500, reason="Internal Error", content_type="text/html")
        err500_resp.text = AsyncMock(return_value="error")
        err500_resp.release = MagicMock()
        host._aiohttp_session.post = AsyncMock(return_value=err500_resp)
        with patch.object(host, "_login_open_port", AsyncMock()):
            with self.assertRaises(ApiError):
                await host.send([{"cmd": "GetDevInfo"}], retry=1)
        err500_resp.release.assert_called_once()

        r404_resp = MagicMock(status=404, reason="Not Found", content_type="text/html")
        r404_resp.text = AsyncMock(return_value="not found")
        r404_resp.release = MagicMock()
        ok_json_resp = MagicMock(status=200, content_type="text/html")
        ok_json_resp.text = AsyncMock(return_value='[{"cmd": "GetDevInfo", "code": 0}]')
        ok_json_resp.release = MagicMock()
        host._aiohttp_session.post = AsyncMock(side_effect=[r404_resp, ok_json_resp])
        with (
            patch.object(host, "_login_open_port", AsyncMock()),
            patch.object(host, "expire_session", AsyncMock()),
        ):
            json_res = await host.send([{"cmd": "GetDevInfo"}], retry=2)
        self.assertEqual(json_res, [{"cmd": "GetDevInfo", "code": 0}])
        r404_resp.release.assert_called_once()
        ok_json_resp.release.assert_called_once()

        wrong_ct_resp = MagicMock(status=200, content_type="application/xml")
        wrong_ct_resp.text = AsyncMock(return_value="<xml/>")
        wrong_ct_resp.release = MagicMock()
        host._aiohttp_session.post = AsyncMock(return_value=wrong_ct_resp)
        with patch.object(host, "_login_open_port", AsyncMock()):
            with self.assertRaises(InvalidContentTypeError):
                await host.send([{"cmd": "GetDevInfo"}], retry=1)
        wrong_ct_resp.release.assert_called_once()

    async def test_send_reolink_com_always_releases_json_response(self) -> None:
        host = _make_host()
        host._aiohttp_session = MagicMock(closed=False)

        ok_resp = MagicMock(status=200, content_type="application/json")
        ok_resp.text = AsyncMock(return_value='{"result": {"code": 0}}')
        ok_resp.release = MagicMock()
        host._aiohttp_session.get = AsyncMock(return_value=ok_resp)

        res = await host.send_reolink_com("https://reolink.com/test", expected_response_type="application/json")
        self.assertEqual(res, {"result": {"code": 0}})
        ok_resp.release.assert_called_once()

        err_resp = MagicMock(status=200, content_type="application/json")
        err_resp.text = AsyncMock(return_value='{"result": {"code": 429}}')
        err_resp.release = MagicMock()
        host._aiohttp_session.get = AsyncMock(return_value=err_resp)

        with self.assertRaises(ApiError):
            await host.send_reolink_com("https://reolink.com/test", expected_response_type="application/json")
        err_resp.release.assert_called_once()

    async def test_subscription_send_releases_response_on_timeout(self) -> None:
        host = _make_host()
        host._subscribe_url = "http://192.0.2.1/onvif"
        host._aiohttp_session = MagicMock(closed=False)

        sub_resp = MagicMock()
        sub_resp.text = AsyncMock(side_effect=asyncio.TimeoutError())
        sub_resp.release = MagicMock()
        host._aiohttp_session.post = AsyncMock(return_value=sub_resp)

        with patch.object(host.baichuan, "privacy_mode", return_value=False):
            with self.assertRaises(ReolinkTimeoutError):
                await host.subscription_send({}, "<xml/>")

        sub_resp.release.assert_called_once()

    async def test_software_version_comparisons_with_non_version_types(self) -> None:
        ver = SoftwareVersion("v3.1.0.951_22041566")
        new_same = NewSoftwareVersion("v3.1.0.951_22041566")
        new_higher = NewSoftwareVersion("v3.2.0.100_23010100")
        self.assertTrue(ver == new_same)
        self.assertTrue(new_same == ver)
        self.assertTrue(ver < new_higher)
        self.assertTrue(new_higher > ver)
        self.assertFalse(ver == None)  # noqa: E711
        self.assertTrue(ver != None)  # noqa: E711
        self.assertFalse(ver == "v3.1.0.951_22041566")
        with self.assertRaises(TypeError):
            _ = ver < None  # type: ignore[operator]
        with self.assertRaises(TypeError):
            _ = ver >= "3.1.0"  # type: ignore[operator]
