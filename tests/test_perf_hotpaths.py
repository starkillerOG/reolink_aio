import unittest
from itertools import cycle
from unittest.mock import MagicMock

from reolink_aio.api import Host
from reolink_aio.baichuan.baichuan import Baichuan
from reolink_aio.baichuan.util import (
    UDP_KEY,
    calc_crc,
    decrypt_udp_baichuan,
    encrypt_udp_baichuan,
)
from reolink_aio.utils import strip_model_str


def _reference_calc_crc(data: bytes) -> bytes:
    crc = 0x00
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xEDB88320
            else:
                crc >>= 1
    return crc.to_bytes(4, byteorder="little")


def _reference_xor_udp(buf: bytes, offset: int) -> bytes:
    key_bytes: list[int] = []
    for key_byte in UDP_KEY:
        shift_k_byte = (key_byte + offset) & 0xFFFFFFFF
        key_bytes.extend(shift_k_byte.to_bytes(4, "little"))
    return bytes(byte ^ k_byte for byte, k_byte in zip(buf, cycle(key_bytes)))


class TestPerfHotpaths(unittest.IsolatedAsyncioTestCase):
    def test_calc_crc_matches_reference(self) -> None:
        samples = [
            b"",
            b"\x00",
            b"\xff\x00\xab\xcd",
            bytes(range(256)) * 5,
            b"<P2P><D2C_C_R/></P2P>",
        ]
        for sample in samples:
            self.assertEqual(calc_crc(sample), _reference_calc_crc(sample))

    def test_udp_xor_matches_reference_and_preserves_leading_zeros(self) -> None:
        for offset in (0, 7, 255, 65535):
            for text in ("", "a", "<P2P><C2D_S/></P2P>", "X" * 300):
                raw = text.encode("utf8")
                expected = _reference_xor_udp(raw, offset)
                encrypted = encrypt_udp_baichuan(text, offset)
                self.assertEqual(encrypted, expected)
                self.assertEqual(decrypt_udp_baichuan(encrypted, offset), raw)

            # Force leading zero bytes in decrypted output to verify big-endian to_bytes length
            zero_prefixed = b"\x00\x00\x00abc"
            enc_zero = _reference_xor_udp(zero_prefixed, offset)
            self.assertEqual(decrypt_udp_baichuan(enc_zero, offset), zero_prefixed)

    async def test_baichuan_cmd_funcs_bound_per_instance(self) -> None:
        host1 = Host("192.0.2.1", "admin", "pw", aiohttp_get_session_callback=MagicMock)
        host2 = Host("192.0.2.2", "admin", "pw", aiohttp_get_session_callback=MagicMock)
        bc1 = Baichuan("192.0.2.1", "admin", "pw", host1)
        bc2 = Baichuan("192.0.2.2", "admin", "pw", host2)

        self.assertIn("SetIsp", bc1.cmd_funcs)
        self.assertIs(bc1.cmd_funcs["SetIsp"].__self__, bc1)
        self.assertIs(bc2.cmd_funcs["SetIsp"].__self__, bc2)
        self.assertIsNot(bc1.cmd_funcs["SetIsp"], bc2.cmd_funcs["SetIsp"])

    def test_strip_model_str_removes_parens_and_spaces(self) -> None:
        self.assertEqual(strip_model_str("RLC-810A (PoE)"), "RLC-810A")
        self.assertEqual(strip_model_str("Reolink Duo 2（WiFi）"), "ReolinkDuo2")
        self.assertEqual(strip_model_str("E1 Pro (v2)（EU）"), "E1Pro")
