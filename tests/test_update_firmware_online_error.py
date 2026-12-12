import unittest
from unittest.mock import AsyncMock, patch

from reolink_aio.api import Host
from reolink_aio.exceptions import ApiError


class TestUpdateFirmwareOnlineError(unittest.IsolatedAsyncioTestCase):
    async def test_online_upgrade_error_is_reported_when_no_download_available(self) -> None:
        host = Host("test-host", "user", "password")
        host._new_online_firmware = 1
        host._latest_sw_version[None] = "New firmware available"
        online_err = ApiError("cmd 'UpgradeOnline': API returned error code 1, response code 400", rspCode=400)

        with (
            patch.object(host, "get_state", AsyncMock()),
            patch.object(host, "supported", return_value=True),
            patch.object(host, "send_setting", AsyncMock(side_effect=online_err)),
        ):
            with self.assertRaises(ApiError) as ctx:
                await host.update_firmware()

        self.assertEqual(ctx.exception.rspCode, 400)
        self.assertIn("online upgrade", str(ctx.exception))
        self.assertIn("response code 400", str(ctx.exception))
        self.assertFalse(host._updating)


if __name__ == "__main__":
    unittest.main()
