import struct
import unittest

from reolink_aio.baichuan.media_decoder import MediaStream

H264_I_FRAME = b"\x00\x00\x00\x01\x67" + b"i" * 20  # starts with a SPS
H264_P_FRAME = b"\x00\x00\x00\x01\x41" + b"p" * 11
FRAME_INTERVAL = 50_000  # microseconds


def _padded(data: bytes) -> bytes:
    return data + b"\x00" * (-len(data) % 8)


def _stream_header() -> bytes:
    return struct.pack("<4sIII", b"1001", 32, 1920, 1080) + b"\x00" * 16


def _video_frame(magic: bytes, frame: bytes, microseconds: int) -> bytes:
    return struct.pack("<4s4sIIII", magic, b"H264", len(frame), 0, microseconds, 0) + _padded(frame)


def _stream(i_magic: bytes, p_magic: bytes) -> bytes:
    """Stream header, i-frame, p-frame, i-frame"""
    return (
        _stream_header()
        + _video_frame(i_magic, H264_I_FRAME, FRAME_INTERVAL)
        + _video_frame(p_magic, H264_P_FRAME, 2 * FRAME_INTERVAL)
        + _video_frame(i_magic, H264_I_FRAME, 3 * FRAME_INTERVAL)
    )


class TestMediaDecoderLens(unittest.TestCase):
    """Synthetic streams, the first digit of the video frame magic is the lens"""

    def _check(self, media: MediaStream) -> None:
        self.assertEqual(media.video_frames, [H264_I_FRAME, H264_P_FRAME, H264_I_FRAME])
        self.assertEqual(media.i_frame_indices, [0, 2])
        self.assertEqual(media.frame_us, [FRAME_INTERVAL, 2 * FRAME_INTERVAL, 3 * FRAME_INTERVAL])
        self.assertEqual(media.video_codec, "H264")
        self.assertEqual((media.width, media.height), (1920, 1080))
        self.assertEqual(media.skipped_bytes, 0)

    def test_first_lens(self) -> None:
        media = MediaStream()
        media.decode_chunk(_stream(b"00dc", b"01dc"))
        self._check(media)

    def test_second_lens(self) -> None:
        media = MediaStream()
        media.decode_chunk(_stream(b"10dc", b"11dc"))
        self._check(media)

    def test_second_lens_split_over_chunks(self) -> None:
        data = _stream(b"10dc", b"11dc")
        for size in (1, 7, 50):
            with self.subTest(size=size):
                media = MediaStream()
                for offset in range(0, len(data), size):
                    media.decode_chunk(data[offset : offset + size], final=False)
                media.decode_chunk(b"")
                self._check(media)

    def test_second_lens_after_unknown_data(self) -> None:
        media = MediaStream()
        media.decode_chunk(b"unknown data" + _stream(b"10dc", b"11dc")[32:])
        self.assertEqual(media.video_frames, [H264_I_FRAME, H264_P_FRAME, H264_I_FRAME])
        self.assertEqual(media.i_frame_indices, [0, 2])
        self.assertEqual(media.skipped_bytes, 12)

    def test_second_lens_first_i_frame_only(self) -> None:
        media = MediaStream(first_i_frame_only=True)
        media.decode_chunk(_stream(b"10dc", b"11dc"))
        self.assertEqual(media.video_frames, [H264_I_FRAME])
        self.assertEqual(media.i_frame_indices, [0])


if __name__ == "__main__":
    unittest.main()
