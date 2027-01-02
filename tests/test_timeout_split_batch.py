from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from reolink_aio.api import Host
from reolink_aio.exceptions import ReolinkTimeoutError


class TestTimeoutSplitBatch(unittest.IsolatedAsyncioTestCase):
    async def test_batch_timeout_splits_into_single_commands(self) -> None:
        host = Host("192.168.1.10", "admin", "secret")
        host._token = "tok"
        host._login_open_port = AsyncMock()  # type: ignore[method-assign]

        async def fake_post(url, json, params, allow_redirects, timeout):  # noqa: ARG001
            if len(json) > 1:
                raise asyncio.TimeoutError("batch hung")
            cmd = json[0]["cmd"]
            resp = MagicMock()
            resp.status = 200
            resp.reason = "OK"
            resp.content_type = "text/html"
            if cmd == "GetAudioAlarm":
                resp.text = AsyncMock(return_value='[{"cmd": "GetAudioAlarm", "code": 1, "error": {"detail": "ability error", "rspCode": -26}}]')
            else:
                resp.text = AsyncMock(return_value=f'[{{"cmd": "{cmd}", "code": 0, "value": {{}}}}]')
            return resp

        host._aiohttp_session.post = fake_post  # type: ignore[method-assign]
        try:
            body = [
                {"cmd": "GetDevInfo", "action": 0, "param": {}},
                {"cmd": "GetAudioAlarm", "action": 0, "param": {}},
                {"cmd": "GetTime", "action": 0, "param": {}},
            ]
            result = await host.send(body, expected_response_type="json", retry=2)
            self.assertEqual([item["cmd"] for item in result], ["GetDevInfo", "GetAudioAlarm", "GetTime"])
            self.assertEqual(result[0]["code"], 0)
            self.assertEqual(result[1]["error"]["rspCode"], -26)
            self.assertEqual(result[2]["code"], 0)
        finally:
            await host._aiohttp_session.close()

    async def test_batch_timeout_raises_when_all_single_commands_timeout(self) -> None:
        host = Host("192.168.1.10", "admin", "secret")
        host._token = "tok"
        host._login_open_port = AsyncMock()  # type: ignore[method-assign]
        host.expire_session = AsyncMock()  # type: ignore[method-assign]

        async def always_timeout(url, json, params, allow_redirects, timeout):  # noqa: ARG001
            raise asyncio.TimeoutError("offline")

        host._aiohttp_session.post = always_timeout  # type: ignore[method-assign]
        try:
            body = [
                {"cmd": "GetDevInfo", "action": 0, "param": {}},
                {"cmd": "GetTime", "action": 0, "param": {}},
            ]
            with self.assertRaises(ReolinkTimeoutError):
                await host.send(body, expected_response_type="json", retry=2)
        finally:
            await host._aiohttp_session.close()

    async def test_batch_timeout_partial_single_timeout_with_broken_cmd(self) -> None:
        host = Host("192.168.1.10", "admin", "secret")
        host._token = "tok"
        host.broken_cmds.add("BrokenCmd")
        host._login_open_port = AsyncMock()  # type: ignore[method-assign]
        host.expire_session = AsyncMock()  # type: ignore[method-assign]

        async def fake_post(url, json, params, allow_redirects, timeout):  # noqa: ARG001
            if len(json) > 1:
                raise asyncio.TimeoutError("batch hung")
            cmd = json[0]["cmd"]
            if cmd == "HungCmd":
                raise asyncio.TimeoutError("single cmd hung")
            resp = MagicMock()
            resp.status = 200
            resp.reason = "OK"
            resp.content_type = "text/html"
            resp.text = AsyncMock(return_value=f'[{{"cmd": "{cmd}", "code": 0, "value": {{}}}}]')
            return resp

        host._aiohttp_session.post = fake_post  # type: ignore[method-assign]
        try:
            body = [
                {"cmd": "BrokenCmd", "action": 0, "param": {}},
                {"cmd": "GetDevInfo", "action": 0, "param": {}},
                {"cmd": "HungCmd", "action": 0, "param": {}},
            ]
            result = await host.send(body, expected_response_type="json", retry=2)
            self.assertEqual([item["cmd"] for item in result], ["BrokenCmd", "GetDevInfo", "Failed"])
            self.assertEqual(result[0]["error"]["rspCode"], -8)
            self.assertEqual(result[1]["code"], 0)
            self.assertEqual(result[2]["error"]["rspCode"], -9999)
        finally:
            await host._aiohttp_session.close()

    async def test_batch_timeout_raises_even_with_broken_cmd_when_all_http_timeout(self) -> None:
        host = Host("192.168.1.10", "admin", "secret")
        host._token = "tok"
        host.broken_cmds.add("BrokenCmd")
        host._login_open_port = AsyncMock()  # type: ignore[method-assign]
        host.expire_session = AsyncMock()  # type: ignore[method-assign]

        async def always_timeout(url, json, params, allow_redirects, timeout):  # noqa: ARG001
            raise asyncio.TimeoutError("offline")

        host._aiohttp_session.post = always_timeout  # type: ignore[method-assign]
        try:
            body = [
                {"cmd": "BrokenCmd", "action": 0, "param": {}},
                {"cmd": "GetDevInfo", "action": 0, "param": {}},
                {"cmd": "GetTime", "action": 0, "param": {}},
            ]
            with self.assertRaises(ReolinkTimeoutError):
                await host.send(body, expected_response_type="json", retry=2)
        finally:
            await host._aiohttp_session.close()
