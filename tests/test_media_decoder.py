"""HLS playlist startup with repeated keyframe timestamps."""

from __future__ import annotations

import struct
import unittest
from unittest.mock import patch

from reolink_aio.baichuan.media_decoder import HLS_INIT, HLS_PLAYLIST, MediaStream
from reolink_aio.exceptions import UnexpectedDataError


def _box(kind: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _fragment(index: int) -> bytes:
    return _box(b"moof") + _box(b"mdat", bytes([index]))


class TestHlsStartup(unittest.IsolatedAsyncioTestCase):
    async def _playlist(self, times: list[float], duration: float = 16) -> dict[str, bytes]:
        media = MediaStream()
        init = _box(b"ftyp") + _box(b"moov")

        async def chunks():
            yield b""

        # Feed the same paired timestamps and fragmented MP4 boxes as stream_mp4, without ffmpeg.
        async def fragments(*args):
            yield init
            for index, timestamp in enumerate(times):
                media._keyframe_times.append(float(timestamp))
                yield _fragment(index)

        with patch.object(media, "stream_mp4", fragments):
            files = {name: data async for name, data in media.stream_hls(chunks(), duration)}
        self.assertEqual(files[HLS_INIT], init)
        return files

    async def test_repeated_first_timestamp(self) -> None:
        files = await self._playlist([0, 0, 2, 4, 6, 8, 10, 12, 14])
        regular = await self._playlist([0, 2, 4, 6, 8, 10, 12, 14])
        self.assertEqual(files[HLS_PLAYLIST], regular[HLS_PLAYLIST])
        self.assertEqual(list(files), [HLS_PLAYLIST, HLS_INIT, "0.m4s", "1.m4s"])
        self.assertEqual(files["0.m4s"], b"".join(_fragment(i) for i in range(4)))
        self.assertEqual(files["1.m4s"], b"".join(_fragment(i) for i in range(4, 9)))

    async def test_short_recording(self) -> None:
        for times in ([0], [0, 0]):
            with self.subTest(times=times):
                files = await self._playlist(times, duration=2)
                self.assertEqual(list(files), [HLS_PLAYLIST, HLS_INIT, "0.m4s"])
                self.assertIn(b"#EXTINF:2.000,", files[HLS_PLAYLIST])
                self.assertEqual(files["0.m4s"], b"".join(_fragment(i) for i in range(len(times))))

    async def test_backwards_timestamp(self) -> None:
        with self.assertRaisesRegex(UnexpectedDataError, "unexpected time"):
            await self._playlist([0, -1, 2])

    async def test_stalled_clock_does_not_buffer_indefinitely(self) -> None:
        with self.assertRaisesRegex(UnexpectedDataError, "unexpected time"):
            await self._playlist([0, 0, 0, 2])
