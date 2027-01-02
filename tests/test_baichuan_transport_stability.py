import asyncio
import unittest
from unittest.mock import MagicMock

from reolink_aio.baichuan.base_protocol import (
    BaichuanBaseClientProtocol,
    BaichuanBaseConnection,
)
from reolink_aio.baichuan.udp_protocol import (
    MAGIC_UDP_BC,
    MAGIC_UDP_CON,
    BaichuanUdpClientProtocol,
    BaichuanUdpConnection,
)
from reolink_aio.baichuan.util import HEADER_MAGIC, calc_crc, encrypt_udp_baichuan
from reolink_aio.exceptions import ReolinkConnectionError, UnexpectedDataError

TEST_HOST = "test-host"


class _DummyConnection(BaichuanBaseConnection):
    async def _create_connection(self):  # type: ignore[override]
        raise NotImplementedError

    def _write(self, data: bytes, cmd_id: int | None = None, full_mess_id: int | None = None) -> None:
        self._protocol = None


def _build_bc_packet(cmd_id: int, mess_id: int, body: bytes, payload_offset: int | None = None) -> bytes:
    header_magic = bytes.fromhex(HEADER_MAGIC)
    cmd_bytes = cmd_id.to_bytes(4, "little")
    len_bytes = len(body).to_bytes(4, "little")
    mess_bytes = mess_id.to_bytes(4, "little")
    status_bytes = (200).to_bytes(2, "little")
    mess_class = bytes.fromhex("1464")
    offset_val = len(body) if payload_offset is None else payload_offset
    offset_bytes = offset_val.to_bytes(4, "little")
    return header_magic + cmd_bytes + len_bytes + mess_bytes + status_bytes + mess_class + offset_bytes + body


def _build_udp_bc_packet(client_id: int, seq_id: int, inner_data: bytes) -> bytes:
    return bytes.fromhex(MAGIC_UDP_BC) + client_id.to_bytes(4, "little") + bytes(4) + seq_id.to_bytes(4, "little") + len(inner_data).to_bytes(4, "little") + inner_data


class TestBaichuanTransportStability(unittest.IsolatedAsyncioTestCase):
    async def test_parse_udp_data_partial_magic_checks_udp_buffer(self) -> None:
        loop = asyncio.get_running_loop()

        async def _noop_drop() -> None:
            return None

        proto = BaichuanUdpClientProtocol(loop, TEST_HOST, _noop_drop, lambda _s, _p: None)
        proto._data = b""

        # Invalid 2-byte prefix must be dropped, not kept because self._data is empty
        proto._udp_data = b"\x00\x01"
        proto.parse_udp_data(2015)
        self.assertEqual(proto._udp_data, b"")

        # Valid 2-byte prefix of MAGIC_UDP_BC must be kept to wait for remaining bytes
        valid_prefix = bytes.fromhex(MAGIC_UDP_BC)[:2]
        proto._udp_data = valid_prefix
        proto.parse_udp_data(2015)
        self.assertEqual(proto._udp_data, valid_prefix)

    async def test_parse_udp_bc_clears_stale_seq_data_without_runtime_error(self) -> None:
        loop = asyncio.get_running_loop()

        async def _noop_drop() -> None:
            return None

        proto = BaichuanUdpClientProtocol(loop, TEST_HOST, _noop_drop, lambda _s, _p: None)
        proto._transport = MagicMock()
        proto.client_id = 123
        proto.host_id = 456
        proto._recv_seq_id = 1
        # Simulate stale seq_id <= _recv_seq_id + 1 remaining in _seq_data alongside future seq_id
        proto._seq_data = {1: b"stale1", 2: b"stale2", 10: b"future"}

        inner = _build_bc_packet(cmd_id=1, mess_id=1, body=b"<ok/>")
        proto._udp_data = _build_udp_bc_packet(client_id=123, seq_id=2, inner_data=inner)
        proto.parse_udp_bc(2015)

        self.assertEqual(proto._recv_seq_id, 2)
        self.assertEqual(list(proto._seq_data.keys()), [10])

    async def test_udp_d2c_disc_schedules_drop_once_and_close_is_clean(self) -> None:
        loop = asyncio.get_running_loop()
        drop_calls = 0

        async def _drop() -> None:
            nonlocal drop_calls
            drop_calls += 1

        proto = BaichuanUdpClientProtocol(loop, TEST_HOST, _drop, lambda _s, _p: None)
        proto.host_id = 456

        xml_body = "<P2P><D2C_DISC/></P2P>"
        mess_id = 7
        enc_payload = encrypt_udp_baichuan(xml_body, mess_id)
        checksum = calc_crc(enc_payload)
        udp_con_pkt = bytes.fromhex(MAGIC_UDP_CON) + len(enc_payload).to_bytes(4, "little") + bytes(4) + mess_id.to_bytes(4, "little") + checksum + enc_payload

        proto._udp_data = udp_con_pkt
        proto.parse_udp_connection(2015)
        proto._udp_data = udp_con_pkt
        proto.parse_udp_connection(2015)
        await asyncio.sleep(0)

        self.assertEqual(drop_calls, 1)

        # Closing a UdpConnection that never received D2C_DISC must not warn about unawaited coroutines
        conn = BaichuanUdpConnection(TEST_HOST)
        await conn.close()

    async def test_send_raises_connection_error_when_protocol_is_none_or_dropped(self) -> None:
        conn = _DummyConnection(TEST_HOST, 9000)
        with self.assertRaises(ReolinkConnectionError):
            await conn.send(b"data", cmd_id=1, full_mess_id=1)

        # Also test when _protocol is cleared during _write()
        loop = asyncio.get_running_loop()
        proto = BaichuanBaseClientProtocol(loop, TEST_HOST)
        conn._protocol = proto
        with self.assertRaises(asyncio.TimeoutError):
            await conn.send(b"data", cmd_id=1, full_mess_id=1, timeout=0.05)
        self.assertEqual(proto.receive_futures, {})

    async def test_set_error_skips_already_done_futures(self) -> None:
        loop = asyncio.get_running_loop()
        proto = BaichuanBaseClientProtocol(loop, TEST_HOST)
        done_future = loop.create_future()
        done_future.cancel()
        pending_future = loop.create_future()
        proto.receive_futures[(1, 1)] = done_future
        proto.receive_futures[(1, 2)] = pending_future

        # Must not raise InvalidStateError for done_future
        proto._set_error("test error", UnexpectedDataError, cmd_id=1, mess_id=1)
        proto._set_error("test error", UnexpectedDataError, cmd_id=1)

        self.assertTrue(done_future.cancelled())
        self.assertIsInstance(pending_future.exception(), UnexpectedDataError)

    async def test_bc_partial_header_invalid_continuation_and_payload_offset_guard(self) -> None:
        loop = asyncio.get_running_loop()
        proto = BaichuanBaseClientProtocol(loop, TEST_HOST)
        fut = loop.create_future()
        proto.receive_futures[(1, 1)] = fut

        # Fragmented magic header < 4 bytes sets time_recv, invalid continuation triggers UnexpectedDataError
        proto.bc_data_received(bytes.fromhex(HEADER_MAGIC)[:2])
        self.assertGreater(proto.time_recv, 0)
        proto.bc_data_received(b"\xff\xff" + b"\x00" * 20)
        self.assertIsInstance(fut.exception(), UnexpectedDataError)
        self.assertEqual(proto._data, b"")

        # payload_offset > rec_len_body must trigger UnexpectedDataError
        fut2 = loop.create_future()
        proto.receive_futures[(1, 2)] = fut2
        bad_pkt = _build_bc_packet(cmd_id=1, mess_id=2, body=b"hello", payload_offset=999)
        proto.bc_data_received(bad_pkt)
        self.assertIsInstance(fut2.exception(), UnexpectedDataError)
        self.assertEqual(proto._data, b"")
